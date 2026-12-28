"""User website-shortcuts (tools data) APIs.

从 assets.py 拆出（test_file_size_rules 600 行预算）：仅承载
``/api/websites/{save,load,sync}`` 与其持久化/校验辅助；文件列表、
OpenGrok、favicon 仍归 assets.py。
"""

import json
import logging
import os
import threading
import urllib.parse
from contextlib import contextmanager
from pathlib import Path

from fastapi import APIRouter, Depends, Request
from starlette.concurrency import run_in_threadpool

from features.auth import (
    CurrentUser,
    require_elevated_admin_when_auth_required,
    require_human_principal_when_auth_required,
)
from features.users import owner_id_from_request
from foundation.config import PROJECT_ROOT, TOOLS_DATA_FILE, WEBSITES_CONFIG_FILE
from foundation.config.paths import example_config_path
from foundation.config.private import read_json_object, write_private_json
from foundation.observability.timestamps import parse_utc, utc_iso
from foundation.web.error_model import ApiError
from foundation.web.errors import handle_api_errors
from foundation.web.responses import error_response, success_response


try:
    import fcntl
except ImportError:  # pragma: no cover - non-POSIX fallback
    fcntl = None

logger = logging.getLogger(__name__)

router = APIRouter()
_TOOLS_DATA_LOCK = threading.RLock()


@contextmanager
def _locked_json_path(path: Path):
    """Serialize read-modify-write across threads and processes for a JSON store."""
    lock_path = path.with_name(f".{path.name}.lock")
    with _TOOLS_DATA_LOCK:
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


def _load_tools_data_strict() -> dict:
    """Read multi-user tools data; raise on corruption/I/O errors to prevent wiping."""
    return read_json_object(Path(TOOLS_DATA_FILE))


def load_tools_data():
    try:
        with _TOOLS_DATA_LOCK:
            if os.path.exists(TOOLS_DATA_FILE):
                with open(TOOLS_DATA_FILE, encoding='utf-8') as f:
                    data = json.load(f)
                return data if isinstance(data, dict) else {}
            return {}
    except Exception as e:
        logger.error(f"[ToolsData] Error loading tools data: {e}")
        return {}


def save_tools_data(tools_data):
    try:
        with _TOOLS_DATA_LOCK:
            write_private_json(Path(TOOLS_DATA_FILE), tools_data)
        return True
    except Exception as e:
        logger.error(f"[ToolsData] Error saving tools data: {e}")
        return False


def _extract_websites_payload(raw_data) -> tuple[dict, str | None]:
    if not isinstance(raw_data, dict):
        return {}, None
    tools = raw_data.get('tools') if isinstance(raw_data.get('tools'), dict) else raw_data
    last_updated = raw_data.get('last_updated') if isinstance(raw_data.get('last_updated'), str) else None
    return (tools if isinstance(tools, dict) else {}), last_updated


def load_default_websites() -> tuple[dict, str, str | None]:
    """Load environment-level default websites from configs/local then configs/examples."""
    candidates = [
        (Path(WEBSITES_CONFIG_FILE), 'local_default'),
        (example_config_path(PROJECT_ROOT, 'websites.json'), 'example_default'),
    ]
    for path, source in candidates:
        if not path.is_file():
            continue
        try:
            with open(path, encoding='utf-8') as f:
                raw_data = json.load(f)
            tools, last_updated = _extract_websites_payload(raw_data)
            if tools:
                return tools, source, last_updated
        except Exception as e:
            logger.error(f"[ToolsData] Error loading default websites from {path}: {e}")
    return {}, 'empty', None


def save_default_websites(tools_data: dict) -> tuple[bool, str | None]:
    last_updated = utc_iso(timespec='auto')
    payload = {
        'schema_version': 1,
        'tools': tools_data,
        'last_updated': last_updated,
    }
    try:
        write_private_json(Path(WEBSITES_CONFIG_FILE), payload)
        return True, last_updated
    except Exception as e:
        logger.error(f"[ToolsData] Error saving default websites: {e}")
        return False, None


def _validate_tools_data(tools_data: dict) -> None:
    """Validate persisted website shortcuts without changing the legacy schema."""
    if len(tools_data) > 50:
        raise ValueError('Too many website categories (maximum 50)')
    if len(json.dumps(tools_data, ensure_ascii=False).encode('utf-8')) > 256 * 1024:
        raise ValueError('Website tools data is too large')

    total_tools = 0
    for category, tools in tools_data.items():
        if not isinstance(category, str) or not category.strip() or len(category) > 80:
            raise ValueError('Invalid website category name')
        if not isinstance(tools, list) or len(tools) > 100:
            raise ValueError('Invalid website tools list')
        total_tools += len(tools)

        for tool in tools:
            if not isinstance(tool, dict):
                raise ValueError('Invalid website tool entry')
            title = tool.get('title')
            url = tool.get('url')
            icon = tool.get('icon', '')
            if not isinstance(title, str) or not title.strip() or len(title) > 200:
                raise ValueError('Invalid website tool title')
            if not isinstance(url, str) or not url.strip() or len(url) > 2048:
                raise ValueError('Invalid website tool URL')
            if not isinstance(icon, str) or len(icon) > 2048:
                raise ValueError('Invalid website tool icon')

            value = url.strip()
            if value.startswith('//') or '\\' in value:
                raise ValueError('Invalid website tool URL')
            parsed = urllib.parse.urlparse(value)
            if parsed.scheme and parsed.scheme.lower() not in {'http', 'https'}:
                raise ValueError('Unsupported website tool URL protocol')
            if value.startswith('/'):
                continue
            candidate = value if parsed.scheme else f'https://{value}'
            try:
                if not urllib.parse.urlparse(candidate).hostname:
                    raise ValueError('Invalid website tool URL')
            except ValueError as exc:
                raise ValueError('Invalid website tool URL') from exc

    if total_tools > 250:
        raise ValueError('Too many website tools (maximum 250)')


def _save_user_tools_entry(all_tools_data, client_id, tools, request):
    """Update and save a single user's tools entry."""
    all_tools_data[client_id] = {
        'tools': tools,
        'last_updated': utc_iso(timespec='auto'),
        'client_ip': request.client.host if request.client else 'unknown',
    }
    return save_tools_data(all_tools_data)


def _persist_user_tools_locked(client_id: str, tools_data: dict, client_ip: str) -> str:
    """Atomically read-modify-write one user's website shortcuts without wiping others."""
    path = Path(TOOLS_DATA_FILE)
    with _locked_json_path(path):
        all_tools_data = _load_tools_data_strict()
        last_updated = utc_iso(timespec='auto')
        all_tools_data[client_id] = {
            'tools': tools_data,
            'last_updated': last_updated,
            'client_ip': client_ip,
        }
        write_private_json(path, all_tools_data)
        return last_updated


def _load_user_tools_payload(client_id: str) -> tuple[dict, str, str | None, bool]:
    all_tools_data = load_tools_data()
    user_data = all_tools_data.get(client_id, {})
    tools = user_data.get('tools', {}) if isinstance(user_data, dict) else {}
    last_updated = user_data.get('last_updated') if isinstance(user_data, dict) else None
    if isinstance(tools, dict) and tools:
        return tools, 'user', last_updated, True
    tools, source, last_updated = load_default_websites()
    return tools, source, last_updated, False


def _sync_user_tools_locked(
    client_id: str,
    local_tools: dict,
    local_timestamp: str | None,
    client_ip: str,
) -> tuple[dict, str, str | None]:
    path = Path(TOOLS_DATA_FILE)
    with _locked_json_path(path):
        all_tools_data = _load_tools_data_strict()
        server_user_data = all_tools_data.get(client_id, {})
        server_tools = server_user_data.get('tools', {}) if isinstance(server_user_data, dict) else {}
        server_timestamp = server_user_data.get('last_updated') if isinstance(server_user_data, dict) else None

        use_local = False
        if (
            isinstance(server_timestamp, str)
            and isinstance(local_timestamp, str)
            and server_timestamp
            and local_timestamp
        ):
            try:
                server_time = parse_utc(server_timestamp)
                local_time = parse_utc(local_timestamp)
                use_local = local_time >= server_time
            except (ValueError, TypeError) as e:
                logger.warning(f"[ToolsData] Error comparing timestamps: {e}, using local data")
                use_local = True
        elif local_tools:
            use_local = True

        if use_local:
            last_updated = utc_iso(timespec='auto')
            all_tools_data[client_id] = {
                'tools': local_tools,
                'last_updated': last_updated,
                'client_ip': client_ip,
            }
            write_private_json(path, all_tools_data)
            return local_tools, 'local', last_updated
        return server_tools, 'server', server_timestamp


@router.post("/api/websites/save")
@handle_api_errors
async def save_user_tools(request: Request):
    """Persist the calling user's tools/shortcuts data."""
    require_human_principal_when_auth_required(request)
    try:
        try:
            data = await request.json()
        except ValueError:
            return error_response('Invalid JSON body', status_code=400)
        if not isinstance(data, dict):
            return error_response('Invalid request body', status_code=400)
        client_id = owner_id_from_request(request)

        if not client_id:
            return error_response('Unable to identify user', status_code=400)

        tools_data = data.get('tools')
        if not isinstance(tools_data, dict):
            return error_response('Invalid tools data format', status_code=400)
        try:
            _validate_tools_data(tools_data)
        except ValueError as exc:
            return error_response(str(exc), status_code=400)

        client_ip = request.client.host if request.client else 'unknown'
        await run_in_threadpool(_persist_user_tools_locked, client_id, tools_data, client_ip)
        logger.info(f"[ToolsData] Saved tools data for {client_id}")
        return success_response(message=None)

    except (OSError, ValueError):
        logger.exception("[ToolsData] Storage error in save_user_tools")
        return ApiError.dependency_unavailable('Tools data storage is unavailable').to_response()
    except Exception:
        logger.exception("[ToolsData] Error in save_user_tools")
        return ApiError.internal('Internal server error').to_response()


@router.get("/api/websites/load")
@handle_api_errors
async def load_user_tools(request: Request):
    """Return the calling user's tools/shortcuts data."""
    try:
        client_id = owner_id_from_request(request)

        if not client_id:
            return error_response('Unable to identify user', status_code=400)

        tools, source, last_updated, has_user_data = await run_in_threadpool(
            _load_user_tools_payload, client_id
        )

        logger.info(
            f"[ToolsData] Loaded tools data for {client_id}, source: {source}, last_updated: {last_updated}"
        )

        return success_response(
            message=None,
            tools=tools,
            last_updated=last_updated,
            source=source,
            has_user_data=has_user_data,
        )

    except OSError:
        logger.exception("[ToolsData] Storage error in load_user_tools")
        return ApiError.dependency_unavailable('Tools data storage is unavailable').to_response()
    except Exception:
        logger.exception("[ToolsData] Error in load_user_tools")
        return ApiError.internal('Internal server error').to_response()


@router.post("/api/websites/save-defaults")
@handle_api_errors
async def save_default_websites_endpoint(
    request: Request,
    _admin: CurrentUser | None = Depends(require_elevated_admin_when_auth_required),
):
    """Persist environment-level default websites to configs/local/websites.json."""
    try:
        try:
            data = await request.json()
        except ValueError:
            return error_response('Invalid JSON body', status_code=400)
        if not isinstance(data, dict):
            return error_response('Invalid request body', status_code=400)
        tools_data = data.get('tools')
        if not isinstance(tools_data, dict):
            return error_response('Invalid tools data format', status_code=400)
        try:
            _validate_tools_data(tools_data)
        except ValueError as exc:
            return error_response(str(exc), status_code=400)

        saved, last_updated = await run_in_threadpool(save_default_websites, tools_data)
        if not saved:
            return ApiError.dependency_unavailable('Failed to save default websites').to_response()
        logger.info("[ToolsData] Saved environment default websites to %s", WEBSITES_CONFIG_FILE)
        return success_response(
            message=None,
            path='configs/local/websites.json',
            last_updated=last_updated,
        )
    except OSError:
        logger.exception("[ToolsData] Storage error in save_default_websites_endpoint")
        return ApiError.dependency_unavailable('Websites default config storage is unavailable').to_response()
    except Exception:
        logger.exception("[ToolsData] Error in save_default_websites_endpoint")
        return ApiError.internal('Internal server error').to_response()


@router.post("/api/websites/sync")
@handle_api_errors
async def sync_user_tools(request: Request):
    """Sync the user's tools data, keeping whichever copy (local or server) is newer."""
    require_human_principal_when_auth_required(request)
    try:
        try:
            data = await request.json()
        except ValueError:
            return error_response('Invalid JSON body', status_code=400)
        if not isinstance(data, dict):
            return error_response('Invalid request body', status_code=400)
        client_id = owner_id_from_request(request)

        if not client_id:
            return error_response('Unable to identify user', status_code=400)

        local_tools = data.get('tools')
        local_timestamp = data.get('timestamp')

        if not isinstance(local_tools, dict):
            return error_response('Invalid local tools data', status_code=400)
        try:
            _validate_tools_data(local_tools)
        except ValueError as exc:
            return error_response(str(exc), status_code=400)

        client_ip = request.client.host if request.client else 'unknown'
        merged_tools, source, last_updated = await run_in_threadpool(
            _sync_user_tools_locked,
            client_id,
            local_tools,
            local_timestamp if isinstance(local_timestamp, str) else None,
            client_ip,
        )

        logger.info(f"[ToolsData] Synced tools data for {client_id}, source: {source}")

        return success_response(
            message=None,
            tools=merged_tools,
            source=source,
            last_updated=last_updated,
        )

    except (OSError, ValueError):
        logger.exception("[ToolsData] Storage error in sync_user_tools")
        return ApiError.dependency_unavailable('Tools data storage is unavailable').to_response()
    except Exception:
        logger.exception("[ToolsData] Error in sync_user_tools")
        return ApiError.internal('Internal server error').to_response()
