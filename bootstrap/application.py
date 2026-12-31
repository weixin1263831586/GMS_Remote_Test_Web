from __future__ import annotations

import json
import os
import re
import time
import uuid
from collections import deque
from contextlib import suppress
from urllib.parse import unquote

from fastapi import FastAPI
from fastapi.middleware.cors import CORSMiddleware
from fastapi.openapi.utils import get_openapi
from fastapi.responses import HTMLResponse, JSONResponse, RedirectResponse
from starlette.concurrency import run_in_threadpool
from starlette.middleware.gzip import GZipMiddleware
from starlette.middleware.trustedhost import TrustedHostMiddleware

from bootstrap.dependencies import AppServices, build_services
from bootstrap.lifecycle import create_lifespan
from bootstrap.production_security import (
    validate_production_security_configuration,
)
from bootstrap.routes import include_routes
from bootstrap.shell_assets import ShellStaticFiles
from bootstrap.shell_templates import create_shell_templates
from features.auth import (
    AUTH_COOKIE_NAME,
    auth_service,
    authentication_required,
    browser_actor_key,
    csrf_rejection_reason,
)
from features.system.metrics import observe_request
from features.system.security_audit_utils import (
    can_audit_path,
    get_audit_operation,
    is_automation_readonly_poll,
    sanitize_audit_path,
    should_audit_request,
    summarize_audit_request,
    summarize_audit_response,
)
from features.users import audit_request_identity
from foundation.config.runtime_env import env_get
from foundation.config.runtime_settings import allowed_origins, runtime_environment
from foundation.media.product import (
    APPLICATION_DESCRIPTION,
    APPLICATION_TITLE,
    APPLICATION_VERSION,
)
from foundation.observability.log_setup import correlated_logs
from foundation.security.audit import classify_request_source, security_audit_logger
from foundation.web.browser_assets import browser_deployment_generation, is_business_asset_url
from foundation.web.error_model import register_api_error_handler
from foundation.web.legacy_deprecation import record_legacy_hit
from foundation.web.responses import error_response
from foundation.web.routing_introspection import bind_app_routes


class UTF8JSONResponse(JSONResponse):
    def render(self, content) -> bytes:
        return json.dumps(
            content,
            ensure_ascii=False,
            allow_nan=False,
            separators=(',', ':'),
        ).encode('utf-8')


def _csv_env(name: str, default: str = '') -> list[str]:
    values = [
        value.strip()
        for value in os.getenv(name, default).split(',')
        if value.strip()
    ]
    return values


_SERVICE_AUTHENTICATED_ROUTES = (
    ('POST', re.compile(r'^/api/cluster/workers/register$')),
    ('POST', re.compile(r'^/api/cluster/workers/[^/]+/heartbeat$')),
    ('POST', re.compile(r'^/api/cluster/workers/[^/]+/commands/poll$')),
    ('POST', re.compile(r'^/api/cluster/workers/[^/]+/commands/[^/]+/ack$')),
    ('POST', re.compile(
        r'^/api/cluster/workers/[^/]+/commands/[^/]+/events$'
    )),
    ('POST', re.compile(
        r'^/api/cluster/workers/[^/]+/adb-proxy/pair-code$'
    )),
    ('GET', re.compile(r'^/api/cluster/workers/[^/]+/firmware/[^/]+$')),
    ('GET', re.compile(
        r'^/api/cluster/workers/[^/]+/report-copies/[^/]+$'
    )),
    ('GET', re.compile(
        r'^/api/cluster/suite-library-download/[^/]+/[^/]+$'
    )),
    ('POST', re.compile(r'^/api/cluster/jobs/[^/]+/events$')),
    ('POST', re.compile(r'^/api/cluster/jobs/[^/]+/artifacts/uploads$')),
    ('GET', re.compile(r'^/api/cluster/jobs/[^/]+/artifacts/uploads/[^/]+$')),
    ('PUT', re.compile(
        r'^/api/cluster/jobs/[^/]+/artifacts/uploads/[^/]+/chunks/\d+$'
    )),
    ('POST', re.compile(
        r'^/api/cluster/jobs/[^/]+/artifacts/uploads/[^/]+/complete$'
    )),
    ('PUT', re.compile(r'^/api/cluster/jobs/[^/]+/artifacts/[^/]+$')),
    ('POST', re.compile(r'^/api/cluster/transfers/[^/]+/complete$')),
    ('POST', re.compile(r'^/api/transfers$')),
    ('GET', re.compile(r'^/api/transfers/[^/]+/status$')),
    ('POST', re.compile(r'^/api/transfers/[^/]+/grants$')),
    ('PUT', re.compile(r'^/api/transfers/[^/]+/parts/\d+$')),
    ('POST', re.compile(r'^/api/transfers/[^/]+/complete$')),
    ('GET', re.compile(r'^/api/transfers/[^/]+$')),
    ('POST', re.compile(r'^/api/automation/gerrit/webhook$')),
    ('GET', re.compile(r'^/metrics$')),
)

_PUBLIC_FIRMWARE_SHARE_DOWNLOAD = re.compile(
    r'^/api/firmware-shares/(?:[0-9a-f]{12}|[0-9a-f]{32})/download$'
)

# 一行安装链路（/api/agent/install → manifest → 包下载）
# 必须在生产认证开启时匿名可用——编译服务器没有浏览器会话。三个路径都只
# 服务公开发布物（bootstrap 脚本、版本清单、包 ZIP），无凭据泄露面；完整性
# 由包 SHA-256 + Ed25519 manifest 签名（bootstrap 内嵌发布公钥）保证。
_PUBLIC_AGENT_PACKAGE_VERSION = re.compile(
    r'^/api/agent/packages/gms-remote-test/\d+\.\d+\.\d+$'
)
_CORRELATION_ID_RE = re.compile(r'[A-Za-z0-9_.:-]+')
_PUBLIC_REVIEW_ROUTES = (
    (
        '/api/devices/deployments/{request_id}/review',
        re.compile(r'/api/devices/deployments/[a-f0-9]{32}/review'),
    ),
    (
        '/api/devices/debug-sessions/{session_id}/review',
        re.compile(r'/api/devices/debug-sessions/[a-f0-9]{32}/review'),
    ),
)
_PUBLIC_EXACT_PATHS = frozenset({
    '/api/auth/status',
    '/api/auth/setup',
    '/api/auth/login',
    '/api/auth/logout',
    # 登录层主动探测客户端 SSH 端口（未装 SSHD 时提前提示安装）。
    '/api/auth/client-ssh-status',
    # 登录前展示请求主机对应的身份。
    '/api/users/current',
    '/api/system/health',
    '/api/system/health/live',
    '/api/system/health/ready',
})
_PUBLIC_GET_HEAD_PATHS = frozenset({
    # jq 安装链依赖匿名安装流程——安装脚本
    # 本身（/api/agent/install.sh）已公开，其下载的 pinned jq 却要求
    # 登录会让无会话的编译服务器装机必然失败。只读二进制、无凭据
    # 泄露面（内容为公开 jq 发布物），精确公开该 GET 路径。
    '/api/system/tools/jq',
    '/api/agent/install',
    # 一行安装器（curl | bash），与 bootstrap 同级公开：内容同样是
    # 公开发布物（绑定了本请求 base URL 的薄包装），无凭据泄露面。
    '/api/agent/install.sh',
    '/api/agent/packages/gms-remote-test/manifest',
    # Controller CA 证书：一行安装器系统校验失败时的 TOFU 信任源，
    # 编译服务器预装 CA 之前没有可用凭据，必须匿名可用。只分发
    # 证书（公开物），绝不涉及私钥。
    '/api/agent/ca.crt',
})
_ACTOR_CHECK_PUBLIC_PATHS = frozenset({
    '/api/auth/status',
    '/api/auth/setup',
    '/api/auth/login',
    '/api/auth/logout',
    '/api/users/current',
})

_SERVICE_ROUTES_BY_METHOD: dict[str, tuple[re.Pattern[str], ...]] = {}
for _method, _pattern in _SERVICE_AUTHENTICATED_ROUTES:
    _SERVICE_ROUTES_BY_METHOD[_method] = (
        *_SERVICE_ROUTES_BY_METHOD.get(_method, ()),
        _pattern,
    )

# 严格 CSP 作用于全部自研页面（inline 事件处理器已全部迁移到 act-bridge
# 事件委托，inline <script> 已外置或转为 application/json 数据标签）。
# 例外：noVNC 上游静态页经 features/system/host/desktop.py 同源代理返回
# （/novnc/... 与 /cluster/novnc/...），vnc.html 自带 inline <script>
# 且内容随上游版本变化，无法用 hash 白名单，故单独使用放宽 script-src
# 的 NOVNC_CSP。入口访问控制由 novnc_access grant 把守，代理路径不新增
# 可注入面。
_STRICT_CSP = (
    "default-src 'self'; base-uri 'self'; object-src 'none'; "
    "frame-ancestors 'self'; frame-src 'self'; form-action 'self'; "
    "script-src 'self'; "
    "style-src 'self' 'unsafe-inline'; img-src 'self' data: https:; "
    "font-src 'self' data:; connect-src 'self' https: ws: wss:; "
    "media-src 'self' blob:; worker-src 'self' blob:"
)
_NOVNC_CSP = (
    "default-src 'self'; base-uri 'self'; object-src 'none'; "
    "frame-ancestors 'self'; frame-src 'self'; form-action 'self'; "
    "script-src 'self' 'unsafe-inline'; "
    "style-src 'self' 'unsafe-inline'; img-src 'self' data: https:; "
    "font-src 'self' data:; connect-src 'self' https: ws: wss:; "
    "media-src 'self' blob:; worker-src 'self' blob:"
)
_SUITE_HTML_PREVIEW_CSP = (
    "sandbox allow-scripts; default-src 'none'; base-uri 'none'; "
    "object-src 'none'; form-action 'none'; frame-ancestors 'self'; "
    "script-src 'unsafe-inline'; style-src 'unsafe-inline'; "
    "img-src data:; connect-src 'none'; font-src data:"
)


def _is_novnc_proxied_path(path: str) -> bool:
    return (
        path == '/novnc'
        or path.startswith('/novnc/')
        or path.startswith('/cluster/novnc/')
    )


def _is_suite_html_preview(request, response) -> bool:
    if request.url.path not in {
        '/api/test/suites/download',
        '/api/cluster/suites/download',
    }:
        return False
    if request.query_params.get('inline', '').lower() not in {'1', 'true'}:
        return False
    media_type = response.headers.get('content-type', '').partition(';')[0].lower()
    return media_type in {'text/html', 'application/xhtml+xml'}


def _is_service_authenticated_path(path: str, method: str) -> bool:
    if not path.startswith('/api/') and path != '/metrics':
        return False
    patterns = _SERVICE_ROUTES_BY_METHOD.get(method.upper())
    if not patterns:
        return False
    return any(pattern.fullmatch(path) for pattern in patterns)


def create_app(services: AppServices | None = None) -> FastAPI:
    services = build_services() if services is None else services
    validate_production_security_configuration()
    auth_service.initialize()
    app = FastAPI(
        title=APPLICATION_TITLE,
        description=APPLICATION_DESCRIPTION,
        version=APPLICATION_VERSION,
        lifespan=create_lifespan(services),
        default_response_class=UTF8JSONResponse,
    )
    app.state.services = services
    app.state.browser_generation = browser_deployment_generation(services.settings.project_root)
    # Convert every ApiError into the standard code/next_actions envelope.
    register_api_error_handler(app)
    auth_required = authentication_required()
    app.state.authentication_required = auth_required

    # CORS 与生产校验共用 GMS_ALLOWED_ORIGINS 单一来源，避免
    # validation config != runtime config 的漂移。
    cors_origins = allowed_origins()
    if cors_origins:
        cors_credentials = os.getenv(
            'CORS_ALLOW_CREDENTIALS',
            'false',
        ).strip().lower() == 'true'
        if cors_credentials and '*' in cors_origins:
            raise RuntimeError(
                'GMS_ALLOWED_ORIGINS cannot contain * when credentials are enabled'
            )
        app.add_middleware(
            CORSMiddleware,
            allow_origins=cors_origins,
            allow_credentials=cors_credentials,
            allow_methods=['*'],
            allow_headers=['*'],
            expose_headers=['X-Request-ID', 'X-Trace-ID'],
        )
    # 环境判断走 foundation.config.runtime_env.runtime_environment() 单一真值，与
    # production_security 校验保持一致，杜绝“校验按生产、HTTP 层按开发”
    # 的 TrustedHosts 漂移。
    environment = runtime_environment()
    trusted_hosts = _csv_env(
        'TRUSTED_HOSTS',
        '*' if environment != 'production' else '',
    )
    if environment == 'production':
        if not trusted_hosts:
            raise RuntimeError('TRUSTED_HOSTS is required in production')
        if '*' in trusted_hosts:
            raise RuntimeError('TRUSTED_HOSTS cannot contain * in production')
    if trusted_hosts:
        app.add_middleware(TrustedHostMiddleware, allowed_hosts=trusted_hosts)
    app.add_middleware(GZipMiddleware, minimum_size=500, compresslevel=5)
    from features.auth.access import get_authenticated_user
    from features.auth.websocket_lifecycle import BrowserWebSocketSessionMiddleware

    app.add_middleware(BrowserWebSocketSessionMiddleware)

    def _is_public_path(path: str, method: str) -> bool:
        if method == 'OPTIONS':
            return True
        if path in {'/', '/favicon.ico'} or path.startswith('/static/'):
            return True
        if path in _PUBLIC_EXACT_PATHS:
            return True
        if method in {'GET', 'HEAD'}:
            if path in _PUBLIC_GET_HEAD_PATHS:
                return True
            if _PUBLIC_AGENT_PACKAGE_VERSION.fullmatch(path):
                return True
            if method == 'GET' and _PUBLIC_FIRMWARE_SHARE_DOWNLOAD.fullmatch(path):
                return True
            if any(
                path == template or pattern.fullmatch(path)
                for template, pattern in _PUBLIC_REVIEW_ROUTES
            ):
                # Public login shells contain no request metadata. Status reads
                # and all approval/mutation endpoints remain authenticated.
                return True
        # Agent 配对码兑换只持有一次性的 code，
        # 编译服务器上没有浏览器会话，必须匿名可用；一次性消费与 TTL
        # 由 auth_service.redeem_agent_enrollment 保证，失败限速由
        # /api/auth/agent-enroll 端点调用 record_auth_failure 保证。
        # 精确匹配该 POST 路径，其他方法/路径不因此公开。
        if method == 'POST' and path == '/api/auth/agent-enroll':
            return True
        return False

    class _PerUserApiRateLimiter:
        """In-memory per-user sliding-window API rate limiter protecting the 40-thread pool."""

        def __init__(self, limit_per_minute: int, window_seconds: float = 60.0) -> None:
            self.limit = max(0, int(limit_per_minute))
            self.window = window_seconds
            self._buckets: dict[str, deque[float]] = {}

        def retry_after(self, key: str) -> int:
            if self.limit <= 0 or not key:
                return 0
            now = time.monotonic()
            cutoff = now - self.window
            bucket = self._buckets.get(key)
            if bucket is None:
                if len(self._buckets) >= 2048:
                    stale = [k for k, dq in self._buckets.items() if not dq or dq[-1] <= cutoff]
                    for k in stale:
                        self._buckets.pop(k, None)
                    if len(self._buckets) >= 2048:
                        oldest = sorted(
                            self._buckets.items(),
                            key=lambda item: item[1][-1] if item[1] else 0.0,
                        )[:256]
                        for k, _ in oldest:
                            self._buckets.pop(k, None)
                bucket = deque()
                self._buckets[key] = bucket
            while bucket and bucket[0] <= cutoff:
                bucket.popleft()
            if len(bucket) >= self.limit:
                return max(1, int(bucket[0] + self.window - now) + 1)
            bucket.append(now)
            return 0

    try:
        api_rate_limit = int(str(env_get('GMS_API_RATE_LIMIT_PER_MINUTE', '600') or '600').strip())
    except ValueError:
        api_rate_limit = 600
    api_rate_limiter = _PerUserApiRateLimiter(api_rate_limit)

    @app.middleware('http')
    async def audit_and_security_headers(request, call_next):
        started_at = time.perf_counter()
        path = request.url.path
        def correlation_id(header: str, prefix: str) -> str:
            supplied = str(request.headers.get(header, '') or '').strip()[:128]
            return supplied if _CORRELATION_ID_RE.fullmatch(supplied) else f'{prefix}-{uuid.uuid4().hex}'

        request_id = correlation_id('X-Request-ID', 'req')
        trace_id = str(request.headers.get('X-Trace-ID', '') or '').strip()[:128]
        if not _CORRELATION_ID_RE.fullmatch(trace_id):
            trace_id = request_id
        request.state.request_id = request_id
        request.state.trace_id = trace_id
        # Resolve through the Bearer-aware helper so an
        # Agent Service Token in the Authorization header wins over any
        # cookie, and an invalid Bearer token does NOT silently fall back to
        # cookie or anonymous identity (fail closed).
        current_user = None
        if not path.startswith('/static/') and path != '/api/system/health/live':
            if request.headers.get('Authorization') or request.cookies.get(AUTH_COOKIE_NAME):
                current_user = await run_in_threadpool(get_authenticated_user, request)
            else:
                current_user = get_authenticated_user(request)
        if current_user:
            request.state.current_user = current_user

        source = classify_request_source(
            request.headers.get('user-agent', ''),
            path,
        )
        is_mcp_path = path == '/mcp' or path.startswith('/mcp/')
        # 服务认证流量与内部自动化高频只读轮询仅在失败时写入安全审计，避免撑大日志。
        is_service_path = _is_service_authenticated_path(path, request.method)
        should_audit = (
            should_audit_request(path, source, request.method)
            and not is_service_path
            and not is_automation_readonly_poll(path, request.method, current_user)
        )
        request_summary = {}
        response_summary = {}
        error_text = None
        response = None
        try:
            try:
                request_summary = await summarize_audit_request(
                    request,
                    should_audit,
                )
            except Exception:
                request_summary = {'captured': False}
            session_required = (
                not _is_public_path(path, request.method)
                and not is_service_path
            )
            # An Authorization header with an invalid
            # Bearer token must fail closed even when auth is not globally
            # enforced (dev mode) — rejected credentials never downgrade to
            # anonymous access.
            credentials_rejected = bool(
                getattr(request.state, 'credentials_rejected', False)
            )
            expected_actor = request.headers.get("X-GMS-Expected-Actor")
            check_actor = session_required or path in _ACTOR_CHECK_PUBLIC_PATHS
            expected_generation = (
                request.headers.get("X-GMS-Expected-Generation") if path.startswith("/api/")
                else request.query_params.get("gms_generation")
                if path.startswith("/static/") or is_business_asset_url(path)
                else None
            )
            if expected_generation and expected_generation != app.state.browser_generation:
                response = error_response(
                    "Web 部署版本已变化，请刷新页面", status_code=409,
                    error_code="deployment_changed",
                )
                response.headers["X-GMS-Deployment-Changed"] = "1"
                response.headers["Cache-Control"] = "no-store"
            elif check_actor and expected_actor is not None and unquote(expected_actor) != browser_actor_key(current_user):
                response = error_response(
                    "登录身份已变化，请刷新页面", status_code=409, error_code="account_changed"
                )
                response.headers["X-GMS-Identity-Changed"] = "1"
                response.headers["Cache-Control"] = "no-store"
            elif (
                (auth_required and session_required and not current_user)
                or (credentials_rejected and session_required)
            ):
                # 浏览器原生导航的下载/预览链接（<a href>、window.open）带
                # Accept: text/html 且不走前端 apiCall（fetch 默认 */*），
                # 会话失效时 Chrome 只显示"无法下载 - 需要授权"死错误。
                # 文档导航改为重定向到 shell，让新标签页呈现登录层；
                # fetch/API 调用保持 JSON 401（apiCall 据此弹登录层）。
                accept = str(request.headers.get('accept', ''))
                if (
                    request.method in ('GET', 'HEAD')
                    and 'text/html' in accept.lower()
                    and 'application/json' not in accept.lower()
                ):
                    # Embedded documents must not instantiate a second Shell.
                    # The owning Shell handles authentication when this marker loads.
                    if request.headers.get('sec-fetch-dest', '').lower() in ('iframe', 'frame'):
                        response = HTMLResponse(
                            '<!doctype html><html lang="zh-CN" data-gms-auth-required>'
                            '<meta charset="utf-8"><title>需要登录</title>'
                            '<body>请在主窗口登录后重试。</body></html>',
                            status_code=401,
                            headers={'Cache-Control': 'no-store'},
                        )
                    else:
                        response = RedirectResponse(url='/', status_code=303)
                else:
                    response = error_response(
                        'Authentication required', status_code=401, detail='Authentication required'
                    )
            else:
                is_bearer_mcp = is_mcp_path and str(
                    request.headers.get('Authorization') or ''
                ).strip().lower().startswith('bearer ')
                csrf_error = '' if is_bearer_mcp else csrf_rejection_reason(request)
                if csrf_error:
                    response = error_response(csrf_error, status_code=403, detail=csrf_error)
                else:
                    retry_after = 0
                    if (
                        (path.startswith('/api/') or is_mcp_path)
                        and not is_service_path
                        and not path.startswith('/api/system/health/')
                        and not path.startswith('/api/auth/')
                    ):
                        rate_key = (
                            f"user:{current_user.resource_owner_id}"
                            if current_user is not None
                            else f"ip:{getattr(request.client, 'host', 'unknown') if request.client else 'unknown'}"
                        )
                        retry_after = api_rate_limiter.retry_after(rate_key)
                    if retry_after > 0:
                        response = error_response(
                            f'请求过于频繁，请在 {retry_after} 秒后重试',
                            status_code=429,
                            error_code='rate_limited',
                        )
                        response.headers['Retry-After'] = str(retry_after)
                    else:
                        with correlated_logs(request_id, trace_id):
                            response = await call_next(request)
        except Exception as exc:
            error_text = str(exc)
            raise
        finally:
            status_code = response.status_code if response else 500
            final_audit = should_audit or (
                status_code >= 400 and can_audit_path(path)
            )
            if final_audit and response:
                try:
                    response, response_summary = await summarize_audit_response(
                        response, path
                    )
                except Exception:
                    response_summary = {'captured': False}
            if final_audit:
                with suppress(Exception):
                    security_audit_logger.enqueue_event(
                        {
                            **audit_request_identity(request),
                            'action_type': (
                                'mcp'
                                if is_mcp_path
                                else ('api' if path.startswith('/api/') else 'page_visit')
                            ),
                            'source': source,
                            'operation': get_audit_operation(
                                path,
                                request.method,
                            ),
                            'method': request.method,
                            'path': sanitize_audit_path(path),
                            'query': security_audit_logger.sanitize_mapping(
                                dict(request.query_params)
                            ),
                            'request_summary': request_summary,
                            'response_summary': response_summary,
                            'status_code': status_code,
                            'duration_ms': round(
                                (time.perf_counter() - started_at) * 1000,
                                2,
                            ),
                            'user_agent': request.headers.get(
                                'user-agent',
                                '',
                            )[:300],
                            'error': error_text,
                            'request_id': request_id,
                            'trace_id': trace_id,
                            'device_claims': list(
                                getattr(
                                    request.state,
                                    'device_lease_tokens',
                                    [],
                                )
                                or []
                            ),
                        }
                    )
            with suppress(Exception):
                observe_request(
                    request,
                    status_code,
                    time.perf_counter() - started_at,
                )
        response.headers["X-GMS-Browser-Generation"] = app.state.browser_generation
        response.headers['X-Request-ID'] = request_id
        response.headers['X-Trace-ID'] = trace_id
        response.headers['X-Content-Type-Options'] = 'nosniff'
        response.headers['X-Frame-Options'] = 'SAMEORIGIN'
        suite_html_preview = _is_suite_html_preview(request, response)
        response.headers['Referrer-Policy'] = (
            'no-referrer' if suite_html_preview else 'same-origin'
        )
        response.headers['Permissions-Policy'] = (
            'camera=(), microphone=(), geolocation=(), payment=(), usb=(self), '
            'clipboard-read=(self), clipboard-write=(self)'
        )
        # script-src 已无 'unsafe-inline'：全部 inline 事件处理器迁移为
        # act-bridge 事件委托（web/static/js/shell/act-bridge.js），全部
        # inline <script> 外置或转为 application/json 数据标签
        # （gms-runtime-config）。运行时 UI 诊断若需 eval 类断点，走
        # Playwright bypass_csp 的隔离上下文（tests/runtime_ui/harness.py）。
        # noVNC 上游代理页与套件 HTML 预览分别使用专用策略。
        if _is_novnc_proxied_path(path):
            response.headers['Content-Security-Policy'] = _NOVNC_CSP
        elif suite_html_preview:
            response.headers['Content-Security-Policy'] = _SUITE_HTML_PREVIEW_CSP
            response.headers['Cache-Control'] = 'no-store'
        else:
            response.headers['Content-Security-Policy'] = _STRICT_CSP
        if request.url.scheme == 'https':
            response.headers['Strict-Transport-Security'] = (
                'max-age=31536000; includeSubDomains'
            )
        if path.startswith('/static/') and response.status_code < 400:
            # Bare dependency/dynamic URLs must revalidate; versioned URLs are
            # short-lived (the server does not retain historical asset bytes).
            response.headers['Cache-Control'] = (
                'public, max-age=300, must-revalidate' if request.query_params.get('v')
                else 'public, no-cache'
            )
        elif path.startswith('/api/') or is_mcp_path:
            response.headers['Cache-Control'] = (
                'no-cache, no-store, must-revalidate'
            )
            successor = record_legacy_hit(request.method, path)
            if successor:
                response.headers['Deprecation'] = 'true'
                response.headers.setdefault('Link', f'<{successor}>; rel="successor-version"')
        return response

    templates = create_shell_templates(
        services.settings.project_root / 'web/shell',
        production=environment == 'production',
    )
    static_dir = services.settings.project_root / 'web/static'
    app.state.browser_assets = templates.asset_versioner
    templates.env.globals["browser_generation"] = app.state.browser_generation
    if static_dir.exists():
        app.mount('/static', ShellStaticFiles(
            directory=static_dir, runtime_bundle=templates.runtime_bundle,
            style_bundle=templates.style_bundle, asset_versioner=templates.asset_versioner,
        ), name='static')
    include_routes(app, templates, services)
    bind_app_routes(app)

    def secured_openapi():
        if app.openapi_schema is not None:
            return app.openapi_schema
        schema = get_openapi(
            title=app.title,
            version=app.version,
            description=app.description,
            routes=app.routes,
        )
        schemes = schema.setdefault('components', {}).setdefault(
            'securitySchemes',
            {},
        )
        schemes['SessionCookie'] = {
            'type': 'apiKey',
            'in': 'cookie',
            'name': AUTH_COOKIE_NAME,
            'description': 'Authenticated browser session cookie.',
        }
        schemes['ServiceBearer'] = {
            'type': 'http',
            'scheme': 'bearer',
            'description': 'Worker or trusted webhook service credential.',
        }
        schema['security'] = [{'SessionCookie': []}]
        for route_path, path_item in schema.get('paths', {}).items():
            for method, operation in path_item.items():
                if method.upper() not in {
                    'GET', 'HEAD', 'POST', 'PUT', 'PATCH', 'DELETE', 'OPTIONS'
                } or not isinstance(operation, dict):
                    continue
                if _is_public_path(route_path, method.upper()):
                    operation['security'] = []
                elif _is_service_authenticated_path(route_path, method.upper()):
                    operation['security'] = [{'ServiceBearer': []}]
                elif (
                    route_path == '/mcp'
                    or route_path.startswith('/mcp/')
                    or route_path == '/api/mcp/client-config'
                ):
                    operation['security'] = [{'SessionCookie': []}, {'ServiceBearer': []}]
        app.openapi_schema = schema
        return schema

    app.openapi = secured_openapi
    return app
