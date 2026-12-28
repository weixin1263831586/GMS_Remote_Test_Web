"""Allowlisted utility tool listing, download, and state persistence routes."""

import json
import logging
import threading
import urllib.parse
from contextlib import contextmanager
from pathlib import Path

from fastapi import APIRouter, Depends, Request
from fastapi.responses import FileResponse
from starlette.concurrency import run_in_threadpool

from features.auth import (
    CurrentUser,
    require_elevated_admin_when_auth_required,
    require_human_principal_when_auth_required,
)
from features.users import owner_id_from_request
from foundation.config import (
    PROJECT_ROOT,
    USER_UTILITY_TOOLS_FILE,
    UTILITY_TOOLS_CONFIG_FILE,
)
from foundation.config.paths import example_config_path
from foundation.config.private import config_file_stamp, read_json_object, write_private_json
from foundation.observability.timestamps import utc_iso
from foundation.web.error_model import ApiError
from foundation.web.errors import handle_api_errors
from foundation.web.responses import error_response, success_response


try:
    import fcntl
except ImportError:  # pragma: no cover - non-POSIX fallback
    fcntl = None

logger = logging.getLogger(__name__)

router = APIRouter()
_UTILITY_JSON_LOCK = threading.RLock()
_MANIFEST_CACHE_LOCK = threading.Lock()
_MANIFEST_CACHE: tuple[Path, tuple[int, int, int, int, int] | None, dict[str, dict[str, str]]] | None = None


@contextmanager
def _locked_json_path(path: Path):
    """Serialize read-modify-write across threads and processes for a JSON store."""
    lock_path = path.with_name(f".{path.name}.lock")
    with _UTILITY_JSON_LOCK:
        if fcntl is None:
            yield
            return
        lock_path.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
        with open(lock_path, "a+", encoding="utf-8") as lock_handle:
            fcntl.flock(lock_handle.fileno(), fcntl.LOCK_EX)
            try:
                yield
            finally:
                fcntl.flock(lock_handle.fileno(), fcntl.LOCK_UN)
UTILITY_TOOLS_DIR = Path(__file__).resolve().parents[2] / 'tools'
# Stable tool IDs — the browser never learns real paths, so files can move
# under tools/ without UI changes. `path` is relative to tools/ and the
# download endpoint serves the file under `download_name`.
UTILITY_TOOL_MANIFEST = {
    'gerrit-patch': {
        'path': 'scripts/utilities/gerrit_patch_export_and_apply.sh',
        'download_name': 'gerrit_patch_export_and_apply_tool.sh',
    },
    'upgrade-tool': {
        'path': 'upgrade_tool',
        'download_name': 'upgrade_tool',
    },
    'misc-img': {
        'path': 'misc.img',
        'download_name': 'misc.img',
    },
}

_ALLOWED_TOOL_STR_FIELDS = {
    'icon': 2048,
    'description': 1000,
    'tool_id': 200,
    'builtin_id': 120,
    'action': 120,
    'scan_task': 120,
    'sync_key': 120,
    'sync_title': 200,
}
_ALLOWED_TOOL_BOOL_FIELDS = ('builtin_editable', 'has_radar_settings')


def _load_json_dict(path: Path) -> dict:
    if not path.is_file():
        return {}
    try:
        with open(path, encoding='utf-8') as f:
            data = json.load(f)
        return data if isinstance(data, dict) else {}
    except Exception as exc:
        logger.error("[UtilityTools] Error loading JSON from %s: %s", path, exc)
        return {}


def _sanitize_download_manifest(raw_manifest) -> dict[str, dict[str, str]]:
    if not isinstance(raw_manifest, dict):
        return {}
    cleaned: dict[str, dict[str, str]] = {}
    for tool_id, entry in raw_manifest.items():
        if not isinstance(tool_id, str) or not tool_id.strip() or len(tool_id) > 120:
            continue
        if not isinstance(entry, dict):
            continue
        rel_path = entry.get('path')
        download_name = entry.get('download_name')
        if (
            isinstance(rel_path, str)
            and rel_path.strip()
            and isinstance(download_name, str)
            and download_name.strip()
        ):
            cleaned[tool_id.strip()] = {
                'path': rel_path.strip(),
                'download_name': download_name.strip(),
            }
    return cleaned


def _effective_download_manifest() -> dict[str, dict[str, str]]:
    global _MANIFEST_CACHE
    config_path = Path(UTILITY_TOOLS_CONFIG_FILE)
    stamp = config_file_stamp(config_path)
    with _MANIFEST_CACHE_LOCK:
        if (
            _MANIFEST_CACHE is not None
            and _MANIFEST_CACHE[0] == config_path
            and _MANIFEST_CACHE[1] == stamp
        ):
            return {key: dict(val) for key, val in _MANIFEST_CACHE[2].items()}
    manifest = {key: dict(val) for key, val in UTILITY_TOOL_MANIFEST.items()}
    local_config = _load_json_dict(config_path)
    manifest.update(_sanitize_download_manifest(local_config.get('download_manifest')))
    with _MANIFEST_CACHE_LOCK:
        _MANIFEST_CACHE = (config_path, stamp, {key: dict(val) for key, val in manifest.items()})
    return manifest


def _resolve_allowed_utility_tool(
    tool_id: str,
    *,
    manifest: dict[str, dict[str, str]] | None = None,
) -> Path:
    effective = _effective_download_manifest() if manifest is None else manifest
    entry = effective.get(tool_id or '')
    if entry is None:
        raise ApiError.forbidden('Tool is not available for download')

    full_path = (UTILITY_TOOLS_DIR / entry['path']).resolve()
    try:
        full_path.relative_to(UTILITY_TOOLS_DIR.resolve())
    except ValueError as error:
        raise ApiError.forbidden('Access denied') from error
    if not full_path.is_file():
        raise ApiError.not_found('File not found')
    return full_path


def _download_name(
    tool_id: str,
    *,
    manifest: dict[str, dict[str, str]] | None = None,
) -> str:
    effective = _effective_download_manifest() if manifest is None else manifest
    return effective[tool_id]['download_name']


def _validate_tool_url(url: str) -> str:
    value = url.strip()
    if not value or len(value) > 2048 or value.startswith('//') or '\\' in value:
        raise ValueError('Invalid utility tool URL')
    parsed = urllib.parse.urlparse(value)
    if parsed.scheme and parsed.scheme.lower() not in {'http', 'https'}:
        raise ValueError('Unsupported utility tool URL protocol')
    if value.startswith('/'):
        return value
    candidate = value if parsed.scheme else f'https://{value}'
    if not urllib.parse.urlparse(candidate).hostname:
        raise ValueError('Invalid utility tool URL')
    return value


def _validate_utility_tool_entry(tool: dict) -> dict:
    if not isinstance(tool, dict):
        raise ValueError('Invalid utility tool entry')
    title = tool.get('title')
    if not isinstance(title, str) or not title.strip() or len(title) > 200:
        raise ValueError('Invalid utility tool title')
    cleaned: dict = {'title': title}
    if 'url' in tool and tool['url'] is not None and str(tool['url']).strip():
        if not isinstance(tool['url'], str):
            raise ValueError('Invalid utility tool URL')
        cleaned['url'] = _validate_tool_url(tool['url'])
    for field, max_len in _ALLOWED_TOOL_STR_FIELDS.items():
        if field in tool and tool[field] is not None:
            val = tool[field]
            if not isinstance(val, str) or len(val) > max_len:
                raise ValueError(f'Invalid utility tool {field}')
            cleaned[field] = val
    for field in _ALLOWED_TOOL_BOOL_FIELDS:
        if field in tool and tool[field] is not None:
            if not isinstance(tool[field], bool):
                raise ValueError(f'Invalid utility tool {field}')
            cleaned[field] = tool[field]
    if 'sync_keys' in tool and tool['sync_keys'] is not None:
        keys = tool['sync_keys']
        if (
            not isinstance(keys, list)
            or len(keys) > 20
            or not all(isinstance(k, str) and len(k) <= 120 for k in keys)
        ):
            raise ValueError('Invalid utility tool sync_keys')
        cleaned['sync_keys'] = list(keys)
    return cleaned


def _validate_utility_tools_state(payload: dict) -> dict:
    if not isinstance(payload, dict):
        raise ValueError('Invalid utility tools payload')
    raw_categories = payload.get('categories')
    if not isinstance(raw_categories, dict):
        raise ValueError('Invalid utility tools categories')
    if len(raw_categories) > 50:
        raise ValueError('Too many utility tool categories (maximum 50)')

    categories: dict[str, list[dict]] = {}
    total_tools = 0
    for category, tools in raw_categories.items():
        if not isinstance(category, str) or not category.strip() or len(category) > 80:
            raise ValueError('Invalid utility tool category name')
        if not isinstance(tools, list) or len(tools) > 100:
            raise ValueError('Invalid utility tools list')
        total_tools += len(tools)
        categories[category] = [_validate_utility_tool_entry(item) for item in tools]

    if total_tools > 250:
        raise ValueError('Too many utility tools (maximum 250)')

    raw_meta = payload.get('category_meta', {})
    if not isinstance(raw_meta, dict) or len(raw_meta) > 50:
        raise ValueError('Invalid utility tools category_meta')
    category_meta: dict[str, dict[str, str]] = {}
    for cat_name, meta in raw_meta.items():
        if not isinstance(cat_name, str) or not cat_name.strip() or len(cat_name) > 80:
            raise ValueError('Invalid category_meta key')
        if not isinstance(meta, dict):
            raise ValueError('Invalid category_meta value')
        entry: dict[str, str] = {}
        for key in ('icon', 'color'):
            if key in meta and meta[key] is not None:
                if not isinstance(meta[key], str) or len(meta[key]) > 64:
                    raise ValueError(f'Invalid category_meta {key}')
                entry[key] = meta[key]
        category_meta[cat_name] = entry

    def _clean_str_list(raw_list, field_name: str) -> list[str]:
        if raw_list is None:
            return []
        if (
            not isinstance(raw_list, list)
            or len(raw_list) > 100
            or not all(isinstance(v, str) and v.strip() and len(v) <= 120 for v in raw_list)
        ):
            raise ValueError(f'Invalid {field_name}')
        return list(dict.fromkeys(raw_list))

    state = {
        'schema_version': 1,
        'categories': categories,
        'category_meta': category_meta,
        'hidden_builtins': _clean_str_list(payload.get('hidden_builtins'), 'hidden_builtins'),
        'hidden_categories': _clean_str_list(payload.get('hidden_categories'), 'hidden_categories'),
    }
    if len(json.dumps(state, ensure_ascii=False).encode('utf-8')) > 256 * 1024:
        raise ValueError('Utility tools data is too large')
    return state


def _extract_utility_state(raw_data: dict) -> tuple[dict | None, str | None]:
    if not isinstance(raw_data, dict) or not isinstance(raw_data.get('categories'), dict):
        return None, None
    try:
        state = _validate_utility_tools_state(raw_data)
    except ValueError as exc:
        logger.warning("[UtilityTools] Ignoring invalid persisted state: %s", exc)
        return None, None
    last_updated = raw_data.get('last_updated') if isinstance(raw_data.get('last_updated'), str) else None
    return state, last_updated


def load_default_utility_tools() -> tuple[dict | None, str, str | None]:
    """Load environment-level default utility tools from configs/local then configs/examples."""
    candidates = [
        (Path(UTILITY_TOOLS_CONFIG_FILE), 'local_default'),
        (example_config_path(PROJECT_ROOT, 'utility_tools.json'), 'example_default'),
    ]
    for path, source in candidates:
        raw_data = _load_json_dict(path)
        if not raw_data:
            continue
        state, last_updated = _extract_utility_state(raw_data)
        if state is not None:
            return state, source, last_updated
    return None, 'empty', None


def load_user_utility_tools_store() -> dict:
    return _load_json_dict(Path(USER_UTILITY_TOOLS_FILE))


def save_user_utility_tools_store(store: dict) -> bool:
    try:
        write_private_json(Path(USER_UTILITY_TOOLS_FILE), store)
        return True
    except Exception as exc:
        logger.error("[UtilityTools] Error saving user utility tools store: %s", exc)
        return False


def _load_utility_tools_for_client(client_id: str) -> tuple[dict | None, str | None, str, bool]:
    store = load_user_utility_tools_store()
    user_entry = store.get(client_id)
    user_state, user_updated = _extract_utility_state(user_entry) if isinstance(user_entry, dict) else (None, None)
    if user_state is not None:
        return user_state, user_updated, 'user', True
    default_state, source, default_updated = load_default_utility_tools()
    return default_state, default_updated, source, False


def _save_user_utility_tools_locked(client_id: str, validated: dict, client_ip: str) -> str:
    path = Path(USER_UTILITY_TOOLS_FILE)
    with _locked_json_path(path):
        store = read_json_object(path)
        last_updated = utc_iso(timespec='auto')
        store[client_id] = {
            **validated,
            'last_updated': last_updated,
            'client_ip': client_ip,
        }
        write_private_json(path, store)
        return last_updated


def _save_default_utility_tools_locked(validated: dict, raw_manifest: object, has_manifest: bool) -> str:
    path = Path(UTILITY_TOOLS_CONFIG_FILE)
    with _locked_json_path(path):
        existing_local = read_json_object(path)
        if has_manifest:
            manifest = _sanitize_download_manifest(raw_manifest)
        else:
            manifest = _sanitize_download_manifest(existing_local.get('download_manifest'))
        last_updated = utc_iso(timespec='auto')
        payload = {
            **validated,
            'download_manifest': manifest,
            'last_updated': last_updated,
        }
        write_private_json(path, payload)
        return last_updated


def _collect_list_utility_tools() -> list[dict]:
    if not UTILITY_TOOLS_DIR.exists():
        return []
    manifest = _effective_download_manifest()
    files = []
    for tool_id in sorted(manifest):
        try:
            entry = _resolve_allowed_utility_tool(tool_id, manifest=manifest)
        except ApiError:
            continue
        stat = entry.stat()
        files.append(
            {
                'tool_id': tool_id,
                'name': _download_name(tool_id, manifest=manifest),
                'size': stat.st_size,
                'modified': stat.st_mtime,
            }
        )
    return files


def _collect_browse_utility_tools() -> list[dict]:
    manifest = _effective_download_manifest()
    files = []
    for tool_id in sorted(manifest):
        try:
            entry = _resolve_allowed_utility_tool(tool_id, manifest=manifest)
        except ApiError:
            continue
        files.append(
            {
                'tool_id': tool_id,
                'name': _download_name(tool_id, manifest=manifest),
                'type': 'file',
                'size': entry.stat().st_size,
            }
        )
    files.sort(key=lambda item: item['name'].lower())
    return files


def _resolve_download_target(tool_id: str) -> tuple[Path, str]:
    manifest = _effective_download_manifest()
    resolved_id = tool_id
    if resolved_id not in manifest:
        resolved_id = next(
            (key for key, entry in manifest.items()
             if tool_id in (entry['download_name'], entry['path'])),
            tool_id,
        )
    full_path = _resolve_allowed_utility_tool(resolved_id, manifest=manifest)
    return full_path, _download_name(resolved_id, manifest=manifest)


@router.get('/api/utility-tools/load')
@handle_api_errors
async def load_utility_tools_state(request: Request):
    """Return the calling user's utility tools state, falling back to environment defaults."""
    client_id = owner_id_from_request(request)
    if not client_id:
        return error_response('Unable to identify user', status_code=400)

    state, last_updated, source, has_user_data = await run_in_threadpool(
        _load_utility_tools_for_client, client_id
    )
    return success_response(
        message=None,
        state=state,
        last_updated=last_updated,
        source=source,
        has_user_data=has_user_data,
    )


@router.post('/api/utility-tools/save')
@handle_api_errors
async def save_utility_tools_state(request: Request):
    """Persist the calling user's utility tools state into data/settings/user_utility_tools.json."""
    require_human_principal_when_auth_required(request)
    try:
        data = await request.json()
    except ValueError:
        return error_response('Invalid JSON body', status_code=400)
    if not isinstance(data, dict):
        return error_response('Invalid request body', status_code=400)

    client_id = owner_id_from_request(request)
    if not client_id:
        return error_response('Unable to identify user', status_code=400)

    raw_state = data.get('state') if isinstance(data.get('state'), dict) else data
    try:
        validated = _validate_utility_tools_state(raw_state)
    except ValueError as exc:
        return error_response(str(exc), status_code=400)

    client_ip = request.client.host if request.client else 'unknown'
    try:
        last_updated = await run_in_threadpool(
            _save_user_utility_tools_locked, client_id, validated, client_ip
        )
    except (OSError, ValueError) as exc:
        logger.error("[UtilityTools] Error saving user utility tools store: %s", exc)
        return ApiError.dependency_unavailable('Failed to save utility tools data').to_response()
    logger.info("[UtilityTools] Saved utility tools state for %s", client_id)
    return success_response(message=None, last_updated=last_updated)


@router.post('/api/utility-tools/save-defaults')
@handle_api_errors
async def save_default_utility_tools_endpoint(
    request: Request,
    _admin: CurrentUser | None = Depends(require_elevated_admin_when_auth_required),
):
    """Persist environment-level default utility tools to configs/local/utility_tools.json."""
    try:
        data = await request.json()
    except ValueError:
        return error_response('Invalid JSON body', status_code=400)
    if not isinstance(data, dict):
        return error_response('Invalid request body', status_code=400)

    raw_state = data.get('state') if isinstance(data.get('state'), dict) else data
    try:
        validated = _validate_utility_tools_state(raw_state)
    except ValueError as exc:
        return error_response(str(exc), status_code=400)

    try:
        last_updated = await run_in_threadpool(
            _save_default_utility_tools_locked,
            validated,
            data.get('download_manifest'),
            'download_manifest' in data,
        )
    except (OSError, ValueError) as exc:
        logger.error("[UtilityTools] Error saving default utility tools: %s", exc)
        return ApiError.dependency_unavailable('Failed to save default utility tools').to_response()
    logger.info("[UtilityTools] Saved environment default utility tools to %s", UTILITY_TOOLS_CONFIG_FILE)
    return success_response(
        message=None,
        path='configs/local/utility_tools.json',
        last_updated=last_updated,
    )


@router.get('/api/tools/list')
@handle_api_errors
async def list_utility_tools(
    _user: CurrentUser | None = Depends(require_human_principal_when_auth_required),
):
    """列出可下载的常用工具文件"""
    files = await run_in_threadpool(_collect_list_utility_tools)
    return success_response(message=None, files=files)


@router.post('/api/tools/browse')
@handle_api_errors
async def browse_utility_tools(
    req: dict,
    request: Request,
    _user: CurrentUser | None = Depends(
        require_human_principal_when_auth_required
    ),
):
    """浏览可下载工具清单，返回与 /api/files/list 相同格式以便复用文件浏览器弹框

    稳定 tool_id 设计：浏览器只看到 tool_id 与 download_name，永远拿不到
    tools/ 下的真实路径，因此这里返回扁平清单、不展开目录层级。
    """
    files = await run_in_threadpool(_collect_browse_utility_tools)
    return success_response(message=None, path='', files=files)


@router.get('/api/tools/download/{tool_id:path}')
@handle_api_errors
async def download_utility_tool(
    tool_id: str,
    _user: CurrentUser | None = Depends(require_human_principal_when_auth_required),
):
    """Download a manifest entry by its ID or a previously published alias."""
    full_path, filename = await run_in_threadpool(_resolve_download_target, tool_id)
    return FileResponse(
        path=str(full_path),
        filename=filename,
        media_type='application/octet-stream',
    )
