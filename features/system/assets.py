"""Assets router - file listing, favicon, and user tools APIs."""

import asyncio
import html
import json
import logging
import mimetypes
import os
import re
import shlex
import stat
import threading
import urllib.parse
from contextlib import contextmanager
from pathlib import Path

import aiohttp
from fastapi import APIRouter, Depends, Query, Request
from fastapi.responses import FileResponse, JSONResponse
from starlette.concurrency import run_in_threadpool

from features.auth import (
    CurrentUser,
    require_elevated_admin_when_auth_required,
    require_human_principal_when_auth_required,
)
from features.system.host.ssh import ssh_manager
from features.system.icon_fetcher import IconFetcher
from features.users import owner_id_from_request
from foundation.config import (
    DEFAULT_FAVICON_TIMEOUT,
    MAX_BATCH_SIZE,
    PROJECT_ROOT,
    TOOLS_DATA_FILE,
    WEBSITES_CONFIG_FILE,
    config_manager,
)
from foundation.config.paths import example_config_path
from foundation.config.private import read_json_object, write_private_json
from foundation.net.outbound import UnsafeOutboundURL, resolve_outbound_target, url_hostname
from foundation.net.outbound_aiohttp import pinned_http_session
from foundation.observability.timestamps import parse_utc, utc_iso
from foundation.web.error_model import ApiError
from foundation.web.errors import handle_api_errors
from foundation.web.responses import error_response, success_response
from foundation.web.responses import ssh_connection_failed_response as _ssh_connection_failed_response

from .utility_tools_api import (
    browse_utility_tools as browse_utility_tools,
)
from .utility_tools_api import (
    download_utility_tool as download_utility_tool,
)
from .utility_tools_api import (
    list_utility_tools as list_utility_tools,
)
from .utility_tools_api import (
    router as utility_tools_router,
)
from .vpn_proxy_api import router as vpn_proxy_router


try:
    import fcntl
except ImportError:  # pragma: no cover - non-POSIX fallback
    fcntl = None

logger = logging.getLogger(__name__)
_TOOLS_DATA_LOCK = threading.RLock()

router = APIRouter()
router.include_router(utility_tools_router)
router.include_router(vpn_proxy_router)


def _remote_list_command(path: str) -> str:
    """Build a non-interactive listing command without exposing shell syntax."""
    return f'ls -la --time-style=+%s -- {shlex.quote(str(path))} 2>/dev/null'


def _expand_user_path(path: str, username: str) -> str:
    """Expand a configured user's home without relying on the server process user."""
    if path == "~":
        return f"/home/{username}"
    if path.startswith("~/"):
        return f"/home/{username}/{path[2:]}"
    return path


def _list_local_files(path: str) -> list[dict]:
    files = []
    with os.scandir(path) as entries:
        for entry in entries:
            entry_stat = entry.stat(follow_symlinks=False)
            is_dir = entry.is_dir(follow_symlinks=True)
            files.append({
                'name': entry.name,
                'type': 'directory' if is_dir else 'file',
                'size': 0 if is_dir else entry_stat.st_size,
                'permissions': stat.filemode(entry_stat.st_mode),
                'modified': int(entry_stat.st_mtime),
            })
    files.sort(key=lambda item: (item['type'] != 'directory', item['name'].lower()))
    return files


@router.post("/api/files/list")
async def list_files(
    req: dict,
    _admin: CurrentUser | None = Depends(require_elevated_admin_when_auth_required),
):
    """文件列表 - 通过SSH连接到远程主机"""
    try:
        config = config_manager.load_config()
        username = config_manager.get_ubuntu_user(config)
        path = str(req.get('path') or '').strip()

        if not path:
            path = str(config.get('suites_path') or f"/home/{username}")
        path = _expand_user_path(path, username)

        if config_manager.is_config_host_local(config):
            path = await asyncio.to_thread(os.path.abspath, path)
            try:
                files = await asyncio.to_thread(_list_local_files, path)
            except FileNotFoundError:
                return error_response('Directory not found', status_code=404)
            except NotADirectoryError:
                return error_response('Path is not a directory', status_code=400)
            except PermissionError:
                return error_response('Permission denied', status_code=403)
            return success_response(
                message=None,
                path=path,
                files=files,
            )

        def _list_remote_files():
            with ssh_manager.optional_connection(config) as ssh:
                if not ssh:
                    return None
                return ssh_manager.execute_command(ssh, _remote_list_command(path))

        command_result = await asyncio.to_thread(_list_remote_files)
        if command_result is None:
            return ssh_connection_failed_response()

        if not command_result.ok:
            # Preserve remote context while exposing the dependency failure as 502.
            detail = (command_result.stderr or command_result.stdout or '').strip()
            return error_response('Failed to list directory on remote host',
                                  status_code=502, detail=detail[:300] or None)

        files = []
        for line in command_result.stdout.split('\n'):
            if line.startswith('total') or not line.strip():
                continue

            # GNU ls emits epoch seconds independent of locale and file age.
            parts = line.split(maxsplit=6)
            if len(parts) == 7:
                permissions = parts[0]
                name = parts[6]
                is_dir = permissions.startswith('d')
                size = parts[4] if not is_dir else '0'

                if name in ['.', '..']:
                    continue

                try:
                    parsed_size = int(size)
                    parsed_modified = int(parts[5])
                except ValueError:
                    continue

                files.append({
                    'name': name,
                    'type': 'directory' if is_dir else 'file',
                    'size': parsed_size,
                    'permissions': permissions,
                    'modified': parsed_modified,
                })

        files.sort(key=lambda x: (x['type'] != 'directory', x['name'].lower()))

        return success_response(
            message=None,
            path=path,
            files=files,
        )
    except Exception:
        logger.exception("Error listing files")
        return ApiError.internal('Internal server error').to_response()


def _build_opengrok_search_url(base_url: str, project: str, query: str, full: bool) -> str:
    params = {'project': project}
    if full:
        params['full'] = query
    else:
        params['defs'] = query
        params['refs'] = query
    return f"{base_url.rstrip('/')}/search?{urllib.parse.urlencode(params)}"


def _parse_opengrok_results(base_url: str, project: str, html_text: str, limit: int = 30):
    results = []
    seen = set()
    base = base_url.rstrip('/')
    pattern = re.compile(r'href=["\']([^"\']*/xref/[^"\']+)["\'][^>]*>(.*?)</a>', re.IGNORECASE | re.DOTALL)

    for match in pattern.finditer(html_text or ''):
        href = html.unescape(match.group(1))
        label = re.sub(r'<[^>]+>', '', html.unescape(match.group(2))).strip()
        if not href:
            continue

        absolute_url = urllib.parse.urljoin(base + '/', href)
        parsed = urllib.parse.urlparse(absolute_url)
        path = parsed.path
        marker = f'/xref/{project}/'
        file_path = path.split(marker, 1)[1] if marker in path else path.split('/xref/', 1)[-1]
        file_path = urllib.parse.unquote(file_path)

        line = None
        if parsed.fragment:
            line_match = re.search(r'\d+', parsed.fragment)
            if line_match:
                line = int(line_match.group(0))

        dedupe_key = (file_path, line)
        if dedupe_key in seen:
            continue
        seen.add(dedupe_key)
        results.append({
            'file': file_path,
            'path': file_path,
            'line': line,
            'label': label or file_path,
            'url': absolute_url,
        })
        if len(results) >= limit:
            break

    return results


@router.post("/api/opengrok/search")
@handle_api_errors
async def search_opengrok(
    req: dict,
    _user: CurrentUser | None = Depends(
        require_elevated_admin_when_auth_required
    ),
):
    """Search configured OpenGrok source index and return parsed source links."""
    query = str(req.get('query') or '').strip()
    if not query:
        return error_response('query 参数不能为空', status_code=400)

    full = bool(req.get('full', False))
    try:
        limit = int(req.get('limit') or 30)
    except (TypeError, ValueError):
        return error_response('limit 必须是整数', status_code=400)
    limit = max(1, min(limit, 100))

    config = config_manager.load_config()
    opengrok_config = config.get('opengrok') or {}
    base_url = str(opengrok_config.get('base_url') or '').strip()
    project = str(opengrok_config.get('default_project') or '').strip()
    if not base_url or not project:
        return error_response('OpenGrok未配置，请在configs/local/config.json中配置opengrok段', status_code=404)

    search_url = _build_opengrok_search_url(base_url, project, query, full)
    try:
        target = await asyncio.to_thread(
            resolve_outbound_target, search_url, allowed_private_hosts={url_hostname(base_url)},
        )
        async with (
            pinned_http_session(target, timeout=15) as session,
            session.get(target.url, allow_redirects=False) as response,
        ):
            if not 200 <= response.status < 300:
                raise ApiError.upstream_failure(f'OpenGrok 返回 HTTP {response.status}')
            body = await response.text(errors='replace')
    except asyncio.TimeoutError as exc:
        raise ApiError.dependency_timeout('OpenGrok 请求超时') from exc
    except UnsafeOutboundURL as exc:
        raise ApiError.dependency_unavailable('OpenGrok 服务地址不可用') from exc
    except (aiohttp.ClientError, OSError) as exc:
        raise ApiError.upstream_failure('无法访问 OpenGrok 服务') from exc

    results = _parse_opengrok_results(base_url, project, body, limit)
    return success_response(
        message=None, query=query, full=full, project=project, search_url=search_url,
        results=results, count=len(results), warning='',
    )


@router.get("/api/favicon/fetch")
@handle_api_errors
async def fetch_website_favicon(
    request: Request,
    url: str = Query(..., description="网站URL"),
    timeout: int = Query(DEFAULT_FAVICON_TIMEOUT, ge=1, le=30, description="超时时间（秒）")
):
    """从网页、站点根目录或图标服务获取 Favicon。"""
    if not url or not url.strip():
        return error_response('URL参数不能为空', status_code=400)

    fetcher = IconFetcher(timeout=timeout)
    try:
        icon_result = await fetcher.fetch_icon_async(url, write_cache=False)

        if icon_result.success:
            logger.info(f"[Favicon] Successfully fetched icon for {url}: {icon_result.icon_url}")
            payload = {
                'icon_url': icon_result.icon_url,
                'icon_type': icon_result.icon_type,
                'source': icon_result.source,
                'size': icon_result.size,
                'original_icon_url': icon_result.original_icon_url
            }
            return success_response(payload)
        else:
            logger.warning(f"[Favicon] Failed to fetch icon for {url}: {icon_result.error}")
            return error_response(
                icon_result.error or '无法获取网站图标',
                status_code=404,
                detail={'fallback_icon': '🌐'}
            )
    finally:
        await fetcher.close()


@router.get("/api/favicon/proxy")
@handle_api_errors
async def proxy_favicon(
    request: Request,
    url: str = Query(..., description="远程图标URL"),
    timeout: int = Query(DEFAULT_FAVICON_TIMEOUT, ge=1, le=30, description="超时时间（秒）")
):
    """把远程图标下载到本地后返回本地文件，失败时返回本地默认图标。"""
    icon_path = IconFetcher.default_icon_path()

    if url and IconFetcher.is_local_static_url(url):
        local_path = IconFetcher.static_url_to_path(url)
        if local_path and await asyncio.to_thread(os.path.exists, local_path):
            icon_path = local_path
    elif url and IconFetcher.is_remote_url(url):
        fetcher = IconFetcher(timeout=timeout)
        try:
            icon_result = await fetcher.localize_icon_url(url)
            local_path = IconFetcher.static_url_to_path(icon_result.icon_url)
            if icon_result.success and local_path and await asyncio.to_thread(os.path.exists, local_path):
                icon_path = local_path
            else:
                logger.debug(f"[FaviconProxy] Using fallback for {url}: {icon_result.error}")
        finally:
            await fetcher.close()

    media_type = mimetypes.guess_type(icon_path)[0] or 'image/svg+xml'
    return FileResponse(icon_path, media_type=media_type)


@router.post("/api/favicon/batch")
@handle_api_errors
async def batch_fetch_favicons(
    request: Request,
    _admin: CurrentUser | None = Depends(
        require_elevated_admin_when_auth_required
    ),
):
    """批量获取网站 Favicon。"""
    try:
        data = await request.json()
    except ValueError:
        return error_response('Invalid JSON body', status_code=400)
    if not isinstance(data, dict):
        return error_response('Invalid request body', status_code=400)
    urls = data.get('urls', [])
    timeout = data.get('timeout', DEFAULT_FAVICON_TIMEOUT)
    if isinstance(timeout, bool) or not isinstance(timeout, (int, float)) or timeout <= 0:
        return error_response('timeout 必须是正数', status_code=400)
    timeout = min(timeout, 30)

    if not isinstance(urls, list):
        return error_response('urls必须是数组格式', status_code=400)

    if len(urls) > MAX_BATCH_SIZE:
        return error_response(f'批量请求不能超过{MAX_BATCH_SIZE}个URL', status_code=400)

    fetcher = IconFetcher(timeout=timeout)
    try:
        results = await fetcher.batch_fetch_icons_async(urls, write_cache=False)
        successful = sum(1 for r in results if r['success'])

        return success_response({
            'results': results,
            'total': len(urls),
            'successful': successful,
            'failed': len(results) - successful
        })
    finally:
        await fetcher.close()





def ssh_connection_failed_response() -> JSONResponse:
    """Return an actionable, semantic failure for an unavailable SSH host."""
    return _ssh_connection_failed_response()


# ==================== User Website-Shortcuts (Tools Data) APIs ====================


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
        path = Path(WEBSITES_CONFIG_FILE)
        with _locked_json_path(path):
            write_private_json(path, payload)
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
