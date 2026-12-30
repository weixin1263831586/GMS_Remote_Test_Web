"""APK 分析辅助函数 - 任务管理、符号索引、JADX反编译"""

import asyncio
import logging
import os
import re
import shutil
import sqlite3
import subprocess
import time
import uuid
from typing import Any

from foundation.config.runtime_env import env_get
from foundation.proc.processes import start_async_process
from foundation.task_runtime.lifecycle import (
    TaskKindContract,
    TaskPhase,
    TaskScope,
    idempotency_key,
    register_task_kind,
    task_identity,
    validate_transition,
)
from foundation.task_runtime.mirror import bound_task_registry
from foundation.task_runtime.registry import TaskExecution, TaskRegistryError
from foundation.task_runtime.tasks import start_background_task
from foundation.transfer.artifact_commit import (
    backup_path,
    pending_path,
    publication_sidecar_suffixes,
    publish_directory,
    reconcile_published_directory,
)
from foundation.transfer.uploads import safe_upload_target_path
from foundation.web.errors import TaskCapacityError
from foundation.web.responses import ApiResponse

from . import runtime
from .jadx_runtime import JadxInstallError, ensure_jadx_installed


logger = logging.getLogger(__name__)

ANDROID_NS = 'http://schemas.android.com/apk/res/android'
JAVA_IDENTIFIER_RE = r'[A-Za-z_$][A-Za-z0-9_$]*'
JAVA_CLASS_DEF_RE = re.compile(
    rf'\b(?:public|protected|private|static|final|abstract|\s)*(class|interface|enum)\s+({JAVA_IDENTIFIER_RE})\b'
)
JAVA_METHOD_DEF_RE = re.compile(
    rf'\b(?:public|protected|private|static|final|synchronized|native|abstract|strictfp|\s)+[\w$<>\[\].?,\s]+\s+({JAVA_IDENTIFIER_RE})\s*\([^;]*\)\s*(?:throws\b[^{{;]*)?(?:\{{|$)'
)
JAVA_FIELD_DEF_RE = re.compile(
    rf'\b(?:public|protected|private|static|final|volatile|transient|\s)+[\w$<>\[\].?,\s]+\s+({JAVA_IDENTIFIER_RE})\s*(?:=|;|,)'
)
JAVA_LOCAL_DEF_RE = re.compile(
    rf'\b(?:final\s+)?(?:[A-Za-z_$][\w$<>.\[\]?]*)(?:\s*<[^;=()]+>)?(?:\[\])?\s+({JAVA_IDENTIFIER_RE})\s*(?:=|;|,)'
)
JAVA_CONTROL_WORDS = {
    'if',
    'for',
    'while',
    'switch',
    'catch',
    'return',
    'throw',
    'new',
    'case',
    'do',
    'else',
    'try',
    'finally',
}
APK_SYMBOL_INDEX_MAX_FILE_SIZE = 2 * 1024 * 1024

# The contract is the single source of truth for this kind's lifecycle:
# transitions, phases, terminal/recovery handling and the progress field.
APK_ANALYSIS = register_task_kind(
    TaskKindContract(
        kind='apk_analysis',
        scope=TaskScope.ACCOUNT,
        transitions={
            'uploaded': {'analyzing'},
            'analyzing': {'analyzing', 'uploaded', 'completed', 'error'},
            'error': {'analyzing'},
            'completed': set(),
        },
        phases={
            'uploaded': TaskPhase.QUEUED,
            'analyzing': TaskPhase.RUNNING,
            'error': TaskPhase.FAILED,
            'completed': TaskPhase.SUCCEEDED,
        },
        terminal=frozenset({'completed'}),
        # An "error" task is retryable and an upload can still be analysed after a
        # restart, so both stay resumable; only a completed analysis is final.
        resumable=frozenset({'uploaded', 'analyzing', 'error'}),
        cancellable=frozenset({'uploaded', 'analyzing'}),
        progress_field='progress',
    )
)


def create_apk_task(task_id, apk_path, filename, owner_id: str, *, actor_id: str):
    """Create an owner-scoped APK task and enforce that account's task quota."""
    identity = task_identity('apk_analysis', {'task_id': task_id, 'owner_id': owner_id})
    task_id, owner_id = identity.task_id, identity.owner_id
    actor_id = str(actor_id or '').strip()
    if not actor_id:
        raise ValueError('APK task actor_id is required')
    os.makedirs(runtime.apk_upload_dir, exist_ok=True)
    with runtime.global_state.apk_analysis_tasks_lock:
        if task_id in runtime.global_state.apk_analysis_tasks:
            raise ValueError('Task ID already exists')
        replace_task_id = None
        owned_tasks = [
            item for item in runtime.global_state.apk_analysis_tasks.items() if item[1].get('owner_id') == owner_id
        ]
        if len(owned_tasks) >= runtime.apk_max_tasks:
            # Quotas follow resource ownership (ADR 0010), for all account
            # roles. Other accounts' tasks neither consume this quota nor
            # become candidates for automatic cleanup.
            removable = [item for item in owned_tasks if item[1].get('status') != 'analyzing']
            if not removable:
                raise TaskCapacityError('APK analysis capacity for this account is full; retry later')
            replace_task_id, _ = min(removable, key=lambda t: t[1].get('timestamp', 0))
        task = {
            'status': 'uploaded',
            'progress': 0,
            'apk_path': apk_path,
            'output_dir': None,
            'filename': filename,
            'timestamp': time.time(),
            'error': None,
            'owner_id': owner_id,
            'actor_id': actor_id,
            'generation': 0,
            'fence_token': '',
        }
        if runtime.apk_task_store is not None:
            runtime.apk_task_store.upsert(task_id, task, replace_task_id=replace_task_id)
        runtime.global_state.apk_analysis_tasks[task_id] = task
        if replace_task_id is not None:
            del runtime.global_state.apk_analysis_tasks[replace_task_id]
            with runtime.apk_upload_locks_lock:
                runtime.apk_upload_locks.pop(replace_task_id, None)
            shutil.rmtree(safe_join(runtime.apk_upload_dir, replace_task_id), ignore_errors=True)


def update_apk_task_metadata(task_id: str, metadata: dict) -> bool:
    """Attach source metadata to an existing APK task under the tasks lock."""
    with runtime.global_state.apk_analysis_tasks_lock:
        task = runtime.global_state.apk_analysis_tasks.get(task_id)
        if task is None:
            return False
        task.update(metadata)
        return True


def can_start_apk_analysis(status: str) -> bool:
    return status != 'analyzing' and validate_transition('apk_analysis', status, 'analyzing')


def apk_execution(task_id: str, task: dict) -> TaskExecution:
    return TaskExecution(task_id, int(task.get('generation', 0)), str(task.get('fence_token') or ''))


def apk_fence_current(owner_id: str, execution: TaskExecution) -> bool:
    registry = bound_task_registry()
    return registry is not None and registry.domain_fence_matches(
        idempotency_key(APK_ANALYSIS.kind, execution.task_id, owner_id=owner_id),
        owner_id=owner_id, generation=execution.generation, token=execution.token,
    )


def transition_apk_task_locked(task_id: str, status: str, *, execution: TaskExecution, **fields) -> bool:
    """Commit only the generation that was authorized by the durable task."""
    task = runtime.global_state.apk_analysis_tasks.get(task_id)
    if (
        task is None
        or apk_execution(task_id, task) != execution
        or not validate_transition('apk_analysis', task['status'], status)
    ):
        return False
    updated = {**task, **fields, 'status': status}
    if runtime.apk_task_store is not None:
        runtime.apk_task_store.upsert(task_id, updated, expected_execution=execution)
    task.update(updated)
    return True


def claim_apk_analysis_locked(
    task_id: str, output_dir: str, *, recovery: bool = False, **fields
) -> TaskExecution | None:
    """Persist the registry-issued generation before scheduling JADX.

    Startup recovery is the only caller that may replace a live analyzing
    attempt. The domain row keeps paths and the copy of the fence; the
    registry is the only issuer. No local token is minted when the registry
    is unbound or the projection has not been delivered.
    """
    task = runtime.global_state.apk_analysis_tasks.get(task_id)
    if task is None or not (can_start_apk_analysis(task['status']) or (recovery and task['status'] == 'analyzing')):
        return None
    prior = apk_execution(task_id, task)
    owner_id = str(task.get('owner_id') or '').strip()
    actor_id = str(task.get('actor_id') or '').strip()
    registry = bound_task_registry()
    store = runtime.apk_task_store
    if registry is None or store is None or not owner_id or not actor_id:
        return None
    store._deliver_apk_outbox()
    try:
        issued = registry.issue_domain_fence(
            idempotency_key(APK_ANALYSIS.kind, task_id, owner_id=owner_id),
            owner_id=owner_id,
            actor_id=actor_id,
            expected_generation=prior.generation + 1,
        )
    except (TaskRegistryError, OSError, sqlite3.Error):
        logger.warning('APK analysis fence was not issued for %s', task_id)
        return None
    execution = TaskExecution(task_id, issued.generation, issued.token)
    if not transition_apk_task_locked(
        task_id,
        'analyzing',
        execution=prior,
        progress=5,
        output_dir=output_dir,
        error=None,
        **fields,
        generation=execution.generation,
        fence_token=execution.token,
    ):
        return None
    return execution


def _get_apk_upload_lock(task_id: str) -> asyncio.Lock:
    with runtime.apk_upload_locks_lock:
        return runtime.apk_upload_locks.setdefault(task_id, asyncio.Lock())


def safe_join(base_dir: str, *parts: str) -> str:
    """Join paths and ensure the result stays under base_dir."""
    return safe_upload_target_path(base_dir, os.path.join(*parts) if parts else '.', allow_nested=True)


def normalize_apk_filename(filename: str | None) -> str:
    """Normalize upload filenames to a safe APK/JAR basename."""
    raw_name = (filename or '').replace('\\', '/')
    basename = os.path.basename(raw_name).strip()
    if not basename or basename in ('.', '..'):
        raise ValueError('文件名无效')
    if not (basename.lower().endswith('.apk') or basename.lower().endswith('.jar')):
        raise ValueError('仅支持 .apk 和 .jar 文件')

    stem, ext = os.path.splitext(basename)
    stem = re.sub(r'[^A-Za-z0-9._ -]+', '_', stem).strip(' ._') or 'app'
    return f'{stem}{ext.lower()}'


def normalize_apk_task_id(upload_id: str | None) -> str:
    """Use UUID task directories only; never trust path-like upload IDs."""
    if not upload_id:
        return str(uuid.uuid4())
    try:
        return str(uuid.UUID(str(upload_id)))
    except (TypeError, ValueError) as exc:
        raise ValueError('非法上传ID') from exc


def cleanup_files(paths: list[str]):
    for path in paths:
        try:
            os.remove(path)
        except FileNotFoundError:
            pass
        except Exception as e:
            logger.warning(f'Failed to remove temporary APK file {path}: {e}')


def get_apk_task(
    task_id: str,
    require_completed: bool = True,
    owner_id: str | None = None,
):
    """获取APK分析任务，返回 (task, error_response)"""
    try:
        task_id = normalize_apk_task_id(task_id)
    except ValueError as e:
        return None, ApiResponse.error(str(e), status_code=400)

    with runtime.global_state.apk_analysis_tasks_lock:
        task = runtime.global_state.apk_analysis_tasks.get(task_id)
        if task is None and runtime.apk_task_store is not None:
            task = runtime.apk_task_store.get(task_id)
            if task is not None:
                runtime.global_state.apk_analysis_tasks[task_id] = task
    if not task:
        return None, ApiResponse.error('任务不存在', status_code=404)
    if owner_id is not None and task.get('owner_id') != owner_id:
        return None, ApiResponse.error('任务不存在', status_code=404)
    if require_completed and task['status'] != 'completed':
        return None, ApiResponse.error('分析尚未完成', status_code=400)
    return task, None


def _read_manifest_xml(task):
    """读取并返回 AndroidManifest.xml 的原始内容"""
    manifest_path = os.path.join(task.get('output_dir', ''), 'resources', 'AndroidManifest.xml')
    if not os.path.exists(manifest_path):
        return None, 'AndroidManifest.xml 未找到'
    with open(manifest_path, encoding='utf-8') as f:
        return f.read(), None


def _get_apk_sources_dir(task) -> str:
    return safe_join(task.get('output_dir', ''), 'sources')


def _add_apk_symbol(symbols: dict[str, list[dict[str, Any]]], name: str, kind: str, path: str, line: int, column: int):
    if not name or name in JAVA_CONTROL_WORDS:
        return
    symbols.setdefault(name, []).append(
        {
            'name': name,
            'kind': kind,
            'path': path,
            'line': line,
            'column': column,
        }
    )


def _index_java_source_file(sources_dir: str, file_path: str, symbols: dict[str, list[dict[str, Any]]]):
    try:
        source_size = os.path.getsize(file_path)
    except OSError:
        return
    if source_size > APK_SYMBOL_INDEX_MAX_FILE_SIZE:
        return

    rel_path = os.path.relpath(file_path, sources_dir)
    try:
        with open(file_path, encoding='utf-8', errors='replace') as f:
            for line_no, line in enumerate(f, start=1):
                stripped = line.strip()
                if not stripped or stripped.startswith('//') or stripped.startswith('*') or stripped.startswith('/*'):
                    continue

                for match in JAVA_CLASS_DEF_RE.finditer(line):
                    _add_apk_symbol(symbols, match.group(2), match.group(1), rel_path, line_no, match.start(2) + 1)

                method_match = JAVA_METHOD_DEF_RE.search(line)
                if method_match:
                    name = method_match.group(1)
                    if name not in JAVA_CONTROL_WORDS:
                        _add_apk_symbol(symbols, name, 'method', rel_path, line_no, method_match.start(1) + 1)
                    continue

                for match in JAVA_FIELD_DEF_RE.finditer(line):
                    _add_apk_symbol(symbols, match.group(1), 'field', rel_path, line_no, match.start(1) + 1)

                for match in JAVA_LOCAL_DEF_RE.finditer(line):
                    name = match.group(1)
                    prefix = line[: match.start(1)].strip()
                    if '(' in prefix and ')' not in prefix:
                        continue
                    _add_apk_symbol(symbols, name, 'local', rel_path, line_no, match.start(1) + 1)
    except UnicodeError:
        logger.warning(f'Failed to decode Java source for APK symbol index: {file_path}')


def _build_apk_symbol_index(task_id: str, task: dict[str, Any]) -> dict[str, list[dict[str, Any]]]:
    with runtime.global_state.apk_analysis_tasks_lock:
        cached = runtime.global_state.apk_analysis_tasks.get(task_id, {}).get('symbol_index')
        if cached is not None:
            return cached

    sources_dir = _get_apk_sources_dir(task)
    symbols: dict[str, list[dict[str, Any]]] = {}
    if not os.path.isdir(sources_dir):
        return symbols

    for root, _, files in os.walk(sources_dir):
        for filename in files:
            if filename.endswith('.java'):
                _index_java_source_file(sources_dir, os.path.join(root, filename), symbols)

    with runtime.global_state.apk_analysis_tasks_lock:
        if task_id in runtime.global_state.apk_analysis_tasks:
            runtime.global_state.apk_analysis_tasks[task_id]['symbol_index'] = symbols
    return symbols


def _score_apk_symbol_candidate(candidate: dict[str, Any], current_path: str, current_line: int) -> tuple[int, int]:
    score = 0
    if candidate.get('path') == current_path:
        score += 100
        if current_line:
            score -= abs(candidate.get('line', 0) - current_line)
    if candidate.get('kind') in ('method', 'field', 'class', 'interface', 'enum'):
        score += 20
    return score, -candidate.get('line', 0)


def _resolve_jadx_path() -> str:
    """Resolve the jadx binary path.

    Deployments may override it via the optional ``jadx_path`` config key —
    some hosts ship a JDK that jadx cannot run with, and the wrapper script
    around a working JDK is a deployment-local concern. Falls back to the
    value bound at startup (``tools/jadx/bin/jadx``) when unset.
    """
    manager = runtime.config_manager
    if manager is not None:
        try:
            configured = str(manager.load_config().get('jadx_path') or '').strip()
        except Exception:
            configured = ''
        if configured:
            return configured
    return runtime.jadx_path


def _is_managed_jadx_default(path: str) -> bool:
    """Only the repository default is auto-provisioned; explicit overrides stay untouched."""
    default_path = os.path.abspath(
        os.path.join(os.path.dirname(__file__), '..', '..', 'tools', 'jadx', 'bin', 'jadx')
    )
    return os.path.abspath(os.path.expanduser(path)) == default_path


def _ensure_jadx_runtime_path(path: str) -> str:
    if not _is_managed_jadx_default(path):
        return path
    cache_root = env_get('GMS_JADX_CACHE_DIR', '').strip()
    if not cache_root:
        cache_root = os.path.join(
            os.path.expanduser('~'), '.cache', 'gms-remote-test'
        )
    return ensure_jadx_installed(cache_root)


def _resolve_jadx_java_home() -> str:
    """Resolve an explicit JAVA_HOME for JADX.

    历史上 JADX 1.4.0 在较新 JDK 上启动失败（缺 default.policy）；当前
    1.5.6 可直接运行于系统 JDK（11+）。部署仍可用 config key
    ``jadx_java_home`` 或环境变量 ``GMS_JADX_JAVA_HOME`` 指定一个已验证的
    JDK 目录；两者都未设置时返回空串（沿用当前 PATH）。
    """
    manager = runtime.config_manager
    if manager is not None:
        try:
            configured = str(manager.load_config().get('jadx_java_home') or '').strip()
        except Exception:
            configured = ''
        if configured:
            return configured
    return env_get('GMS_JADX_JAVA_HOME', '').strip()


def _jadx_subprocess_env() -> dict[str, str] | None:
    """构造 JADX 子进程环境：验证 java 可执行后才注入 JAVA_HOME/PATH。"""
    java_home = _resolve_jadx_java_home()
    if not java_home:
        return None
    java_bin = os.path.join(java_home, 'bin', 'java')
    if not (os.path.isfile(java_bin) and os.access(java_bin, os.X_OK)):
        raise FileNotFoundError(
            'jadx_java_home 配置的 bin/java 不存在或不可执行: 缺少 '
            f'{os.path.basename(java_home)}/bin/java；请修正 jadx_java_home'
        )
    env = dict(os.environ)
    env['JAVA_HOME'] = java_home
    env['PATH'] = os.path.join(java_home, 'bin') + os.pathsep + env.get('PATH', '')
    return env


def _jadx_output_has_sources(output_dir: str) -> bool:
    """True iff jadx 的输出树包含至少一个反编译 .java 源文件。"""
    sources_dir = os.path.join(output_dir, 'sources')
    if not os.path.isdir(sources_dir):
        return False
    return any(any(filename.endswith('.java') for filename in files) for _root, _dirs, files in os.walk(sources_dir))


def _jadx_tmp_output_dir(output_dir: str, execution: TaskExecution) -> str:
    """Isolate output by attempt; a stale child cannot overwrite a newer attempt."""
    return output_dir + '.tmp-' + execution.token


def _cleanup_stale_jadx_temps(output_dir: str) -> None:
    """Remove leftover staged directories after a task has safely finalized."""
    if not output_dir:
        return
    parent = os.path.dirname(output_dir)
    prefix = os.path.basename(output_dir) + '.tmp-'
    if not parent or not os.path.isdir(parent):
        return
    try:
        entries = list(os.scandir(parent))
    except OSError:
        return
    sidecar_suffixes = publication_sidecar_suffixes()
    for entry in entries:
        name = entry.name
        if not name.startswith(prefix) or name.endswith(sidecar_suffixes):
            continue
        if entry.is_symlink() or os.path.lexists(backup_path(entry.path)) or os.path.lexists(pending_path(entry.path)):
            continue
        shutil.rmtree(entry.path, ignore_errors=True)


def _publish_jadx_output_locked(
    task_id: str, tmp_output: str, output_dir: str, execution: TaskExecution, **fields
) -> bool:
    """Publish an attempt and compensate if its durable completion is rejected.

    The caller holds the Controller task lock. Keep the previous tree until
    the generation-checked task row and its outbox receipt have committed.
    """
    if not _jadx_output_has_sources(tmp_output):
        # 退出码正常但产物不可读：不切换，也不写成完成。
        transition_apk_task_locked(
            task_id,
            'error',
            execution=execution,
            partial=False,
            jadx_exit_code=fields.get('jadx_exit_code'),
            jadx_error_count=fields.get('jadx_error_count'),
            error='jadx 产物未能回读，分析未完成',
        )
        return False

    def commit() -> bool:
        # The staged tree was checked before the swap. Completion is the
        # published tree, so read that directory back before the task can
        # become completed. A rejected commit restores the previous tree.
        if not _jadx_output_has_sources(output_dir):
            return False
        return transition_apk_task_locked(
            task_id,
            'completed',
            execution=execution,
            output_dir=output_dir,
            **fields,
        )

    def committed() -> bool | None:
        # A failed database call may have committed before it raised.
        # Never roll back files referenced by a confirmed completion.
        if runtime.apk_task_store is None:
            return False
        persisted = runtime.apk_task_store.get(task_id)
        if persisted and apk_execution(task_id, persisted) == execution:
            if persisted.get('status') == 'completed':
                with runtime.global_state.apk_analysis_tasks_lock:
                    current = runtime.global_state.apk_analysis_tasks.get(task_id)
                    if current is not None:
                        current.update(persisted)
                return True
            return False
        return None  # Ownership changed: preserve artifacts for reconciliation.

    with runtime.global_state.apk_analysis_tasks_lock:
        current_task = runtime.global_state.apk_analysis_tasks.get(task_id)
        owner_id = str(current_task.get('owner_id') or '') if current_task else ''
    if not owner_id:
        return False
    return publish_directory(
        tmp_output, output_dir, commit=commit, committed=committed,
        authorize=lambda: apk_fence_current(owner_id, execution),
    )


def _record_apk_receipt(
    owner_id: str,
    actor_id: str,
    task_id: str,
    generation: int,
    output_dir: str,
) -> None:
    """Best-effort diagnosis receipt after the swapped sources are readable."""
    from foundation.diagnosis import record_diagnosis_observation

    record_diagnosis_observation(
        owner_id,
        actor_id,
        'apk_analysis',
        task_id,
        fingerprint=task_id,
        evidence_revision=str(generation),
        result={
            'read_model': {
                'kind': 'apk_analysis',
                'task_id': task_id,
                'output_dir': output_dir,
            },
            'outcome': 'completed',
        },
        context_label='APK analysis',
    )


def _count_jadx_errors(stderr_text: str) -> int | None:
    match = re.search(r'finished with errors, count:\s*(\d+)', stderr_text)
    return int(match.group(1)) if match else None


async def _stop_jadx_process(process: asyncio.subprocess.Process) -> None:
    """SIGTERM, then SIGKILL if the child ignores it.

    An unbounded ``wait()`` after terminate left the task ``analyzing``
    when jadx did not exit, and delete stayed 409.
    """
    if process.returncode is not None:
        return
    process.terminate()
    try:
        await asyncio.wait_for(process.wait(), timeout=5)
    except asyncio.TimeoutError:
        process.kill()
        await process.wait()


_jadx_semaphores: dict[int, asyncio.Semaphore] = {}


def _get_jadx_semaphore() -> asyncio.Semaphore:
    from foundation.config.runtime_env import env_get

    loop = asyncio.get_running_loop()
    loop_id = id(loop)
    sem = _jadx_semaphores.get(loop_id)
    if sem is None:
        raw = str(env_get("GMS_JADX_MAX_CONCURRENT", "2") or "2").strip()
        try:
            limit = max(1, int(raw))
        except ValueError:
            limit = 2
        if len(_jadx_semaphores) >= 16:
            _jadx_semaphores.clear()
        sem = asyncio.Semaphore(limit)
        _jadx_semaphores[loop_id] = sem
    return sem


async def run_jadx_analysis(task_id: str, apk_path: str, output_dir: str, *, execution: TaskExecution):
    """后台运行 jadx 反编译（写入独立临时目录，产物检查通过后原子切换）。"""
    tmp_output = _jadx_tmp_output_dir(output_dir, execution)
    try:
        with runtime.global_state.apk_analysis_tasks_lock:
            current = runtime.global_state.apk_analysis_tasks.get(task_id)
            if (
                current is None
                or current.get('status') != 'analyzing'
                or current.get('apk_path') != apk_path
                or apk_execution(task_id, current) != execution
            ):
                return
            if not transition_apk_task_locked(
                task_id,
                'analyzing',
                execution=execution,
                progress=10,
                error=None,
                partial=False,
                jadx_exit_code=None,
                jadx_error_count=None,
            ):
                return
        # 上次中断遗留的临时目录先清掉，避免旧产物混入本次判定（反编译树可达
        # 数万文件，删除放线程池）。
        await asyncio.to_thread(shutil.rmtree, tmp_output, ignore_errors=True)

        # Download and verify this large optional tool only when APK analysis is requested.
        jadx_path = await asyncio.to_thread(_ensure_jadx_runtime_path, _resolve_jadx_path())
        jadx_threads = min(max(os.cpu_count() or 2, 2), 8)
        cmd = [
            jadx_path,
            '-d',
            tmp_output,
            '-j',
            str(jadx_threads),
            '-m',
            'simple',
            '--log-level',
            'error',
            '--no-debug-info',
            '--comments-level',
            'none',
            '-Pdex-input.verify-checksum=no',
            apk_path,
        ]
        async with _get_jadx_semaphore():
            process = await start_async_process(
                *cmd,
                stdout=asyncio.subprocess.PIPE,
                stderr=asyncio.subprocess.PIPE,
                env=_jadx_subprocess_env(),
            )
            try:
                _stdout, stderr = await asyncio.wait_for(process.communicate(), timeout=runtime.jadx_timeout)
            except asyncio.TimeoutError as exc:
                await _stop_jadx_process(process)
                raise subprocess.TimeoutExpired(
                    cmd,
                    runtime.jadx_timeout,
                ) from exc
            except asyncio.CancelledError:
                await _stop_jadx_process(process)
                shutil.rmtree(tmp_output, ignore_errors=True)
                with runtime.global_state.apk_analysis_tasks_lock:
                    transition_apk_task_locked(
                        task_id,
                        'uploaded',
                        execution=execution,
                        progress=0,
                        error='Analysis interrupted by Controller shutdown',
                    )
                raise

        code = process.returncode
        decoded_error = stderr.decode('utf-8', errors='replace') if code else ''
        partial = bool(code) and _jadx_output_has_sources(tmp_output)
        if code and not partial:
            shutil.rmtree(tmp_output, ignore_errors=True)
            with runtime.global_state.apk_analysis_tasks_lock:
                transition_apk_task_locked(
                    task_id,
                    'error',
                    execution=execution,
                    partial=False,
                    jadx_exit_code=code,
                    jadx_error_count=None,
                    error=decoded_error[-500:] or 'jadx 反编译失败',
                )
            return

        error_count = _count_jadx_errors(decoded_error) if partial else None
        receipt = None
        with runtime.global_state.apk_analysis_tasks_lock:
            current = runtime.global_state.apk_analysis_tasks.get(task_id)
            if (
                current is None
                or current.get('status') != 'analyzing'
                or current.get('apk_path') != apk_path
                or apk_execution(task_id, current) != execution
            ):
                shutil.rmtree(tmp_output, ignore_errors=True)
                return
            if runtime.apk_task_store is not None:
                persisted = runtime.apk_task_store.get(task_id)
                if (
                    not persisted
                    or apk_execution(task_id, persisted) != execution
                    or persisted['status'] != 'analyzing'
                ):
                    shutil.rmtree(tmp_output, ignore_errors=True)
                    return
            completed = _publish_jadx_output_locked(
                task_id,
                tmp_output,
                output_dir,
                execution,
                progress=100,
                error=None,
                partial=partial,
                jadx_exit_code=code,
                jadx_error_count=error_count,
            )
            if completed:
                _cleanup_stale_jadx_temps(output_dir)
            else:
                shutil.rmtree(tmp_output, ignore_errors=True)
            receipt = (
                (
                    str(current.get('owner_id') or ''),
                    str(current.get('actor_id') or ''),
                )
                if completed
                else None
            )
        if receipt and receipt[0] and receipt[1]:
            _record_apk_receipt(receipt[0], receipt[1], task_id, execution.generation, output_dir)
        if partial:
            logger.warning(
                'jadx analysis task %s kept partial output (rc=%s, count=%s)',
                task_id,
                code,
                error_count,
            )
    except JadxInstallError as exc:
        shutil.rmtree(tmp_output, ignore_errors=True)
        logger.warning('JADX runtime provisioning failed for APK task %s: %s', task_id, exc)
        with runtime.global_state.apk_analysis_tasks_lock:
            transition_apk_task_locked(
                task_id, 'error', execution=execution, partial=False,
                jadx_exit_code=None, jadx_error_count=None, error=f'JADX {exc}',
            )
    except subprocess.TimeoutExpired:
        shutil.rmtree(tmp_output, ignore_errors=True)
        with runtime.global_state.apk_analysis_tasks_lock:
            transition_apk_task_locked(
                task_id,
                'error',
                execution=execution,
                partial=False,
                jadx_exit_code=None,
                jadx_error_count=None,
                error=f'jadx 反编译超时（超过{runtime.jadx_timeout}秒）',
            )
    except Exception:
        logger.exception('jadx analysis task %s failed', task_id)
        with runtime.global_state.apk_analysis_tasks_lock:
            if runtime.apk_task_store is not None:
                try:
                    persisted = runtime.apk_task_store.get(task_id)
                except (OSError, sqlite3.Error):
                    logger.exception('APK completion outcome unknown; retaining artifacts for recovery')
                    return
                if not persisted or apk_execution(task_id, persisted) != execution:
                    return
                if persisted['status'] != 'analyzing':
                    current = runtime.global_state.apk_analysis_tasks.get(task_id)
                    if current and apk_execution(task_id, current) == execution:
                        current.update(persisted)
                    return
            has_unreconciled = await asyncio.to_thread(
                lambda: os.path.lexists(backup_path(tmp_output)) or os.path.lexists(pending_path(tmp_output))
            )
            if has_unreconciled:
                logger.error(
                    'APK publication left unreconciled backup for %s; retaining artifacts for recovery', task_id
                )
                return
            shutil.rmtree(tmp_output, ignore_errors=True)
            try:
                transition_apk_task_locked(
                    task_id,
                    'error',
                    execution=execution,
                    partial=False,
                    jadx_exit_code=None,
                    jadx_error_count=None,
                    error='APK 分析失败：内部错误（详见服务端日志）',
                )
            except (OSError, sqlite3.Error):
                logger.exception('Failed to persist APK error status for %s', task_id)


def _reconcile_jadx_publication(output_dir: str, execution: TaskExecution, *, completed: bool) -> None:
    """Recover the current attempt's interrupted publication under the Controller lock.

    A backup is created before the staged tree replaces the visible tree.
    Only a durable completed row authorizes deleting that backup. Otherwise
    restore the previous visible tree before a new generation can be issued.
    Keep the staged tree for recovery diagnostics.
    """
    if not execution.token:
        return
    if not re.fullmatch(r'[0-9a-f]{32}', execution.token):
        raise ValueError('Invalid persisted APK publication fence')
    staged = _jadx_tmp_output_dir(output_dir, execution)
    reconcile_published_directory(
        staged,
        output_dir,
        committed=completed,
        readable=_jadx_output_has_sources,
    )


def recover_apk_analysis_tasks() -> list[asyncio.Task]:
    """Resume interrupted JADX tasks after the Controller has acquired its lock."""

    recovered: list[asyncio.Task] = []
    with runtime.global_state.apk_analysis_tasks_lock:
        candidates = [
            (task_id, dict(task))
            for task_id, task in runtime.global_state.apk_analysis_tasks.items()
            if task.get('status') in {'analyzing', 'completed'}
        ]
    for task_id, task in candidates:
        apk_path = str(task.get('apk_path') or '')
        output_dir = str(task.get('output_dir') or '')
        try:
            task_root = os.path.realpath(safe_join(runtime.apk_upload_dir, normalize_apk_task_id(task_id)))
            resolved_apk = os.path.realpath(apk_path)
            safe_output = safe_join(
                runtime.apk_upload_dir,
                task_id,
                'jadx_output',
            )
        except ValueError:
            task_root = ''
            resolved_apk = ''
            safe_output = ''
        if (
            not os.path.isfile(resolved_apk)
            or not resolved_apk.startswith(task_root + os.sep)
            or not resolved_apk.lower().endswith(('.apk', '.jar'))
            or os.path.realpath(output_dir) != os.path.realpath(safe_output)
        ):
            if task['status'] == 'analyzing':
                with runtime.global_state.apk_analysis_tasks_lock:
                    transition_apk_task_locked(
                        task_id,
                        'error',
                        execution=apk_execution(task_id, task),
                        error='Interrupted analysis files failed integrity validation',
                    )
            continue
        with runtime.global_state.apk_analysis_tasks_lock:
            current = runtime.global_state.apk_analysis_tasks.get(task_id)
            prior = apk_execution(task_id, task)
            if not current or apk_execution(task_id, current) != prior or current['status'] != task['status']:
                continue
            try:
                if runtime.apk_task_store is not None:
                    persisted = runtime.apk_task_store.get(task_id)
                    if (
                        not persisted
                        or apk_execution(task_id, persisted) != prior
                        or persisted['status'] != task['status']
                    ):
                        continue
                _reconcile_jadx_publication(safe_output, prior, completed=task['status'] == 'completed')
            except (OSError, ValueError, sqlite3.Error):
                logger.exception('APK publication reconciliation blocked recovery for %s', task_id)
                continue
            if task['status'] == 'completed':
                _cleanup_stale_jadx_temps(safe_output)
                continue
            execution = claim_apk_analysis_locked(task_id, safe_output, recovery=True)
        if execution is None:
            continue
        task_handle = schedule_jadx_analysis(task_id, apk_path, safe_output, execution=execution)
        recovered.append(task_handle)
    return recovered


def schedule_jadx_analysis(
    task_id: str,
    apk_path: str,
    output_dir: str,
    *,
    execution,
) -> asyncio.Task:
    """Start one JADX analysis task in global background_tasks with exception logging."""
    def _finish(done: asyncio.Task) -> None:
        runtime.global_state.background_tasks.discard(done)

    task_handle = start_background_task(
        run_jadx_analysis(task_id, apk_path, output_dir, execution=execution),
        name=f"apk-jadx-{task_id}",
        logger=logger,
        on_done=_finish,
    )
    runtime.global_state.background_tasks.add(task_handle)
    return task_handle
