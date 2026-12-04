"""GMS Assistant local boot shell and same-origin HTTPS proxy.

The proxy must never hold the browser's DOM lifecycle hostage: the bare
``/gms-assistant`` document returns a tiny LOCAL shell immediately
(DOMContentLoaded fires right away) and the upstream SPA loads
asynchronously inside a nested frame with a boot overlay, a hard timeout
and a retry button.  An unconfigured/slow/dead Assistant degrades to an
error card instead of a 15s+ blank navigation.

Split out of ``api.py`` to keep the system router reviewable
(see docs/architecture/adr/0002-feature-foundation-boundary.md).
"""

import asyncio
import logging
import os
import re
from urllib.parse import urlparse

from fastapi import APIRouter, Request
from fastapi.responses import (
    HTMLResponse,
    JSONResponse,
    RedirectResponse,
    Response,
)
from yarl import URL

from foundation.config import config_manager
from foundation.gms_assistant_url import (
    assistant_is_loopback,
    assistant_transport_allowed,
    assistant_url_parts,
)
from foundation.outbound import resolve_outbound_target, url_hostname
from foundation.outbound_aiohttp import pinned_http_session


logger = logging.getLogger(__name__)
router = APIRouter()

# Query marker that makes /gms-assistant/ proxy the upstream index. The
# local boot shell points its inner frame at it; without the marker the
# empty path returns the boot shell itself (no recursion).
_ASSISTANT_UPSTREAM_BOOT_QUERY = "__gms_boot=upstream"

# Hard cap for buffered upstream responses: the proxy reads the whole body
# into memory, so an unbounded upstream could exhaust Controller memory.
_GMS_ASSISTANT_MAX_RESPONSE_BYTES = 16 * 1024 * 1024

# Hard cap for proxied request bodies (chat POSTs etc.). Same rationale as
# the response cap — the body is fully buffered before relay — and it must
# hold even when the upstream later grows attachment support.
_GMS_ASSISTANT_MAX_REQUEST_BYTES = 16 * 1024 * 1024

_DEFAULT_ASSISTANT_CHAT_PATH = "/public/agents/7f43a8ef-400b-4578-ab64-60607673e3e8/chat"
_DEV_PATH_SEGMENTS = frozenset({"@vite", "@react-refresh", "@id", "@fs", "src", "node_modules"})


class _UpstreamResponseTooLargeError(Exception):
    """Upstream body exceeded _GMS_ASSISTANT_MAX_RESPONSE_BYTES."""


class _RequestBodyTooLargeError(Exception):
    """Client request body exceeded _GMS_ASSISTANT_MAX_REQUEST_BYTES."""


async def _read_capped_request_body(request: Request) -> bytes:
    """Read the request body with a hard size cap (awaitable)."""

    chunks: list[bytes] = []
    total = 0
    async for chunk in request.stream():
        total += len(chunk)
        if total > _GMS_ASSISTANT_MAX_REQUEST_BYTES:
            raise _RequestBodyTooLargeError()
        chunks.append(chunk)
    return b"".join(chunks)

_ASSISTANT_BOOT_SHELL = """<!doctype html>
<html lang="zh-CN" data-ui-type-root="assistant-boot">
<head>
<meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1">
<title>GMS助手</title>
<link rel="stylesheet" href="/static/css/theme.css?v=20261201-compact-table-cells">
<link rel="stylesheet" href="/static/css/typography.css?v=20261203-markdown-reader">
<style>
  html, body { margin: 0; height: 100%; background: var(--page-background);
      }
  #assistant-upstream-frame { position: fixed; inset: 0; width: 100%;
      height: 100%; border: 0; }
  #assistant-boot { position: fixed; inset: 0; display: flex;
      align-items: center; justify-content: center; background: var(--page-background);
      transition: opacity .25s ease; }
  #assistant-boot.done { opacity: 0; pointer-events: none; }
  .boot-card { text-align: center; color: var(--text-primary); }
  .boot-spinner { width: 34px; height: 34px; margin: 0 auto 14px;
      border: 3px solid var(--border-color); border-top-color: var(--primary-color);
      border-radius: 50%; animation: boot-spin 0.9s linear infinite; }
  #assistant-boot.error .boot-spinner { display: none; }
  @keyframes boot-spin { to { transform: rotate(360deg); } }
  #assistant-boot-retry { margin-top: 14px; padding: 8px 22px;
      border: 1px solid var(--border-color); border-radius: 8px; background: var(--primary-gradient); color: var(--text-on-accent);
      cursor: pointer; }
  #assistant-boot-retry:hover { background: var(--primary-gradient-hover); }
</style>
</head>
<body>
<iframe id="assistant-upstream-frame" src="/gms-assistant/?__GMS_BOOT_MARKER__"
        title="GMS助手"></iframe>
<div id="assistant-boot"><div class="boot-card">
  <div class="boot-spinner"></div>
  <div id="assistant-boot-text">正在连接 GMS 助手…</div>
  <button id="assistant-boot-retry" type="button" hidden>重试</button>
</div></div>
<script>
(function () {
  var BOOT_TIMEOUT_MS = 20000;
  var frame = document.getElementById('assistant-upstream-frame');
  var boot = document.getElementById('assistant-boot');
  var text = document.getElementById('assistant-boot-text');
  var retry = document.getElementById('assistant-boot-retry');
  var settled = false;
  var timer = null;

  function armTimer() {
    if (timer) clearTimeout(timer);
    timer = setTimeout(fail, BOOT_TIMEOUT_MS);
  }
  function settle() {
    if (settled) return;
    settled = true;
    if (timer) clearTimeout(timer);
    boot.classList.add('done');
  }
  function fail() {
    if (settled) return;
    settled = true;
    if (timer) clearTimeout(timer);
    boot.classList.add('error');
    text.textContent = 'GMS 助手服务暂不可用（未配置或上游无响应）';
    retry.hidden = false;
  }
  retry.addEventListener('click', function () {
    settled = false;
    boot.classList.remove('error');
    retry.hidden = true;
    text.textContent = '正在连接 GMS 助手…';
    frame.src = '/gms-assistant/?__GMS_BOOT_MARKER__&retry=' + Date.now();
    armTimer();
  });
  frame.addEventListener('error', fail);
  frame.addEventListener('load', function () {
    // Same-origin peek: the proxy answers hard failures with a small JSON
    // error body instead of the upstream document — treat that as a boot
    // failure instead of hiding the overlay over an error page.
    try {
      var doc = frame.contentDocument;
      var bodyText = doc && doc.body ? (doc.body.textContent || '') : '';
      var payload = null;
      try { payload = JSON.parse(bodyText); } catch (parseError) { payload = null; }
      if (payload && payload.boot_error === true) { fail(); return; }
    } catch (err) { /* cross-origin: trust the load event */ }
    settle();
  });
  armTimer();
})();
</script>
</body>
</html>
"""

# The controller shell deliberately keeps style-src restricted to
# same-origin CSS.  Remove the assistant's optional Google Fonts link so
# the iframe uses its local/system fallback fonts without producing CSP
# violations.
_EXTERNAL_GOOGLE_FONT_LINK_RE = re.compile(
    r"<link\b(?=[^>]*\bhref\s*=\s*['\"]https://fonts\.(?:googleapis|gstatic)\.com(?:/[^'\"]*)?['\"])[^>]*>\s*",
    re.IGNORECASE,
)


def _gms_assistant_boot_shell() -> str:
    return _ASSISTANT_BOOT_SHELL.replace("__GMS_BOOT_MARKER__", _ASSISTANT_UPSTREAM_BOOT_QUERY)


def _gms_assistant_entry_url() -> str:
    """Resolve the full entry URL from environment or product config."""
    env_url = str(os.getenv("GMS_ASSISTANT_URL") or "").strip()
    if env_url:
        return env_url.rstrip("/")
    config = config_manager.load_config()
    external = config.get("external_services") or {}
    return str(external.get("gms_assistant_url") or "").strip().rstrip("/")


def _gms_assistant_upstream() -> str:
    """Use only the origin for asset and API proxy requests."""
    try:
        parsed = assistant_url_parts(_gms_assistant_entry_url())
        return f"{parsed.scheme}://{parsed.netloc}"
    except ValueError:
        return ""


@router.get("/gms-assistant/entry", include_in_schema=False)
async def gms_assistant_entry():
    """Keep the upstream BrowserRouter pathname on every navigation."""
    try:
        path = assistant_url_parts(_gms_assistant_entry_url()).path
    except ValueError:
        path = ""
    # Old origin-only configurations retain their original chat entry.
    entry_path = path.rstrip("/") or _DEFAULT_ASSISTANT_CHAT_PATH
    return RedirectResponse(
        entry_path,
        headers={"Cache-Control": "no-store"},
    )


def _gms_assistant_api_key() -> str:
    """Return the server-side API key used by the Assistant upstream."""
    env_key = str(os.getenv("GMS_ASSISTANT_API_KEY") or "").strip()
    if env_key:
        return env_key
    external = config_manager.load_config().get("external_services") or {}
    return str(external.get("gms_assistant_api_key") or "").strip()


def _cleartext_assistant_key_allowed() -> bool:
    """Opt-in forwarding of the Assistant key to a plain-HTTP LAN upstream.

    Off by default: anyone able to read that segment can replay the key
    against the Assistant. HTTPS and loopback upstreams never need this.
    """
    env_value = str(os.getenv("GMS_ASSISTANT_ALLOW_CLEARTEXT_KEY") or "").strip().lower()
    if env_value:
        return env_value in {"1", "true", "yes", "on"}
    external = config_manager.load_config().get("external_services") or {}
    return external.get("gms_assistant_allow_cleartext_key") is True


def _assistant_key_required_error(upstream: str, request: Request, *, key_configured: bool) -> JSONResponse:
    """One actionable failure instead of a page of repeated upstream 401s."""
    if key_configured:
        message = (
            "GMS 助手接口需要 X-API-Key。上游使用明文 HTTP，按安全策略不会发送密钥。"
            "请将上游改为 HTTPS，"
            "或显式设置 GMS_ASSISTANT_ALLOW_CLEARTEXT_KEY=1 允许内网明文转发。"
        )
        actions = [
            "把 GMS 助手上游换成 HTTPS 地址（推荐）",
            "或设置 GMS_ASSISTANT_ALLOW_CLEARTEXT_KEY=1 后重启服务",
        ]
    else:
        message = (
            "GMS 助手接口需要 X-API-Key，但服务端尚未配置访问密钥："
            "请在 configs/secrets/environment.json 设置 GMS_ASSISTANT_API_KEY，"
            "或写入 external_services.gms_assistant_api_key。"
        )
        actions = ["设置 GMS_ASSISTANT_API_KEY 后重启服务"]
    logger.warning("[GMS_ASSISTANT_PROXY] 上游要求密钥但无法发送: %s", upstream)
    return _assistant_boot_error(message, request, 502, next_actions=actions)


def _gms_assistant_upstream_allowed(upstream: str) -> bool:
    """Enforce the shared transport policy on every proxied request."""
    return assistant_transport_allowed(upstream)


def _rewrite_gms_assistant_content(
    text: str,
    request: Request,
    proxy_base: str = "",
    upstream: str = "",
) -> str:
    """Rewrite upstream absolute URLs to this HTTPS origin."""
    text = _EXTERNAL_GOOGLE_FONT_LINK_RE.sub("", text)
    upstream = upstream or _gms_assistant_upstream()
    if not upstream:
        return text
    upstream_https = re.sub(r"^http://", "https://", upstream)
    base = proxy_base.rstrip("/")
    replacements = {
        upstream: base,
        upstream_https: base,
        upstream.replace("/", "\\/"): base.replace("/", "\\/"),
        upstream_https.replace("/", "\\/"): base.replace("/", "\\/"),
    }
    for old, new in replacements.items():
        text = text.replace(old, new)

    # Vite development HTML and transformed imports use absolute module paths.
    # Route these through the existing scoped proxy, never the Controller root.
    root_prefixes = (
        "/assets/", "/api/", "/src/", "/@vite/", "/@id/", "/@fs/",
        "/node_modules/", "/@react-refresh", "/favicon.ico", "/favicon.svg",
        "/v1/",
    )
    for prefix in root_prefixes:
        text = text.replace(f'"{prefix}', f'"{base}{prefix}')
        text = text.replace(f"'{prefix}", f"'{base}{prefix}")
        text = text.replace(f"`{prefix}", f"`{base}{prefix}")
    if base and _gms_assistant_dev_proxy_enabled() and "<script" in text and "@react-refresh" in text:
        # React's Vite preamble is normally inline, which strict Controller CSP
        # rejects. Replace only that preamble with a known same-origin module;
        # never enable unsafe-inline for arbitrary upstream scripts.
        text = _VITE_REACT_PREAMBLE_RE.sub(
            lambda _match: f'<script type="module" src="{base}/__vite_react_preamble.js"></script>',
            text,
        )
    return text


_VITE_REACT_PREAMBLE_RE = re.compile(
    r'<script\b(?=[^>]*\btype\s*=\s*["\x27]module["\x27])[^>]*>'
    r'(?:(?!</script>).)*?@react-refresh'
    r'(?:(?!</script>).)*?__vite_plugin_react_preamble_installed__'
    r'(?:(?!</script>).)*?</script\s*>',
    re.IGNORECASE | re.DOTALL,
)
_VITE_REACT_PREAMBLE = """import RefreshRuntime from "/gms-assistant/@react-refresh";
RefreshRuntime.injectIntoGlobalHook(window);
window.$RefreshReg$ = () => {};
window.$RefreshSig$ = () => (type) => type;
window.__vite_plugin_react_preamble_installed__ = true;
"""


def _assistant_boot_error(
    message: str, request: Request, status_code: int, next_actions: list[str] | None = None,
) -> JSONResponse:
    return JSONResponse(
        content={"success": False, "boot_error": True, "error": message,
                 **({"next_actions": next_actions} if next_actions else {}),
                 "request_id": getattr(request.state, "request_id", None)},
        status_code=status_code,
    )


async def _proxy_gms_assistant_path(path: str, request: Request, proxy_base: str = ""):
    """Same-origin HTTPS proxy for the external GMS assistant upstream."""
    upstream = _gms_assistant_upstream()
    if upstream and not _gms_assistant_upstream_allowed(upstream):
        logger.warning(
            "[GMS_ASSISTANT_PROXY] 上游必须为 HTTPS（仅回环或内网 IPv4 地址允许 HTTP），忽略: %s",
            upstream,
        )
        upstream = ""
    if not upstream:
        if path.startswith("public/agents/") and path.endswith("/chat"):
            return HTMLResponse(
                """<!doctype html><html lang='zh-CN' data-ui-type-root='assistant-unconfigured'><meta charset='utf-8'>
<title>GMS助手未配置</title><link rel="stylesheet" href="/static/css/theme.css?v=20261201-compact-table-cells"><link rel="stylesheet" href="/static/css/ui-sizing.css?v=20261201-compact-table-cells"><link rel="stylesheet" href="/static/css/typography.css?v=20261203-markdown-reader"><style>
body{margin:0;color:var(--text-primary);background:var(--page-background)}
main{max-width:640px;margin:8vh auto;padding:28px;background:var(--card-bg);border:1px solid var(--border-color);border-radius:12px}
code{background:var(--lighter-bg);padding:3px 6px;border-radius:4px}
</style><body class="ui-page-edge"><main><h2>GMS助手暂未配置</h2>
<p>请点击 GMS 助手页面右上角的配置按钮，填写服务地址并保存。</p>
</main>""",
                status_code=200,
            )
        return _assistant_boot_error(
            "GMS助手未配置，请设置 external_services.gms_assistant_url", request, 503
        )
    # Use the transport's normalized path for authorization as well as routing.
    try:
        target = URL(upstream).with_path("/" + path)
    except ValueError:
        return _assistant_boot_error("GMS 助手上游地址无效", request, 502)
    if target.path.lstrip("/").partition("/")[0] in _DEV_PATH_SEGMENTS and not _gms_assistant_dev_proxy_enabled():
        return _assistant_boot_error("GMS 助手开发资源未启用", request, 404)
    upstream_url = str(target)
    if request.url.query:
        upstream_url = f"{upstream_url}?{request.url.query}"

    # 请求头白名单：绝不把浏览器的会话凭证（Cookie/Authorization，即
    # Controller 全域登录态）转发给 Assistant 上游——上游拿到即可重放
    # 直连 Controller。上游鉴权只使用服务端保管的 X-API-Key。
    forwarded_request_headers = {
        "accept",
        "accept-language",
        "content-type",
        "user-agent",
        "x-request-id",
        "x-trace-id",
    }
    request_headers = {
        key: value
        for key, value in request.headers.items()
        if key.lower() in forwarded_request_headers
    }
    key_path = target.path.startswith("/api/public/agents/")
    assistant_api_key = ""
    key_delivered = False
    if key_path:
        assistant_api_key = _gms_assistant_api_key()
        if assistant_api_key and (
            urlparse(upstream).scheme == "https"
            or assistant_is_loopback(upstream)
            or _cleartext_assistant_key_allowed()
        ):
            request_headers["X-API-Key"] = assistant_api_key
            key_delivered = True
    request_headers["Host"] = urlparse(upstream).netloc

    # 响应头黑名单：除跳板/缓存类头外，必须剥离会话写入与服务器指纹。
    excluded_response_headers = {
        "connection",
        "content-encoding",
        "content-length",
        "content-security-policy",
        "date",
        "etag",
        "expires",
        "keep-alive",
        "last-modified",
        "proxy-authenticate",
        "server",
        "set-cookie",
        "te",
        "trailer",
        "transfer-encoding",
        "upgrade",
        "www-authenticate",
        "x-frame-options",
    }

    try:
        body = await _read_capped_request_body(request)
    except _RequestBodyTooLargeError:
        logger.warning(
            "[GMS_ASSISTANT_PROXY] 请求体超过 %d 字节上限，已拒绝: %s/%s",
            _GMS_ASSISTANT_MAX_REQUEST_BYTES,
            upstream,
            path,
        )
        return JSONResponse(
            content={
                "success": False,
                "error": "请求体超过代理上限",
                "request_id": getattr(request.state, "request_id", None),
            },
            status_code=413,
        )

    try:
        resolved = await asyncio.to_thread(
            resolve_outbound_target, upstream_url, allowed_private_hosts={url_hostname(upstream)},
        )
        async with pinned_http_session(resolved, timeout=60) as session, session.request(
            request.method,
            resolved.url,
            headers=request_headers,
            data=body,
            allow_redirects=False,
        ) as upstream_response:
            chunks = []
            total = 0
            while True:
                chunk = await upstream_response.content.read(65536)
                if not chunk:
                    break
                total += len(chunk)
                if total > _GMS_ASSISTANT_MAX_RESPONSE_BYTES:
                    raise _UpstreamResponseTooLargeError(upstream_url)
                chunks.append(chunk)
            body = b"".join(chunks)
            content_type = upstream_response.headers.get("content-type", "")
            # A key-gated public API answered 401 while this proxy could not
            # attach the key: surface one actionable message instead of letting
            # the upstream page retry into the same failure forever.
            if upstream_response.status == 401 and key_path and not key_delivered:
                return _assistant_key_required_error(upstream, request, key_configured=bool(assistant_api_key))
            response_headers = {
                key: value
                for key, value in upstream_response.headers.items()
                if key.lower() not in excluded_response_headers
            }

            if upstream_response.status in {301, 302, 303, 307, 308}:
                location = response_headers.get("Location") or response_headers.get("location")
                if location:
                    response_headers["Location"] = location.replace(upstream, "/gms-assistant")

            if any(marker in content_type for marker in ("text/", "javascript", "json")):
                try:
                    text = body.decode(upstream_response.charset or "utf-8", errors="replace")
                    body = _rewrite_gms_assistant_content(
                        text, request, proxy_base=proxy_base, upstream=upstream
                    ).encode("utf-8")
                    response_headers.pop("Content-Length", None)
                    response_headers.pop("content-length", None)
                except Exception:
                    logger.debug("[GMS_ASSISTANT_PROXY] 跳过内容重写: %s", upstream_url, exc_info=True)

            return Response(
                content=body,
                status_code=upstream_response.status,
                media_type=content_type.split(";")[0] if content_type else None,
                headers=response_headers,
            )
    except _UpstreamResponseTooLargeError:
        logger.error(
            "[GMS_ASSISTANT_PROXY] 上游响应超过 %d 字节上限，已中止: %s",
            _GMS_ASSISTANT_MAX_RESPONSE_BYTES,
            upstream_url,
        )
        return _assistant_boot_error("GMS助手服务暂不可用", request, 502)
    except Exception:
        # 详细异常只写服务端日志；前端只拿到通用错误与 request_id，
        # 避免把内部连接细节（地址/超时/证书错误）泄漏给浏览器。
        logger.exception("[GMS_ASSISTANT_PROXY] 代理失败 %s", upstream_url)
        return _assistant_boot_error("GMS助手服务暂不可用", request, 502)


@router.api_route(
    "/gms-assistant/{path:path}",
    methods=["GET", "POST", "PUT", "PATCH", "DELETE", "OPTIONS"],
    include_in_schema=False,
)
async def proxy_gms_assistant(path: str, request: Request):
    if path == "__vite_react_preamble.js" and request.method == "GET":
        if not _gms_assistant_dev_proxy_enabled():
            return _assistant_boot_error("GMS 助手开发资源未启用", request, 404)
        return Response(
            _VITE_REACT_PREAMBLE,
            media_type="text/javascript",
            headers={"Cache-Control": "no-store"},
        )
    if (
        request.method == "GET"
        and re.fullmatch(r"public/agents/[A-Za-z0-9_-]+/chat/?", path)
    ):
        # Existing bookmarks used the scoped pathname, which React cannot match.
        target = "/" + path.rstrip("/")
        if request.url.query:
            target += "?" + request.url.query
        return RedirectResponse(target, headers={"Cache-Control": "no-store"})
    # The bare document must never await the upstream — return the local
    # boot shell immediately and let it load the upstream asynchronously
    # (marker query opts back into proxying, no recursion).
    if (
        not path
        and request.method == "GET"
        and _ASSISTANT_UPSTREAM_BOOT_QUERY not in request.url.query
    ):
        return HTMLResponse(_gms_assistant_boot_shell())
    return await _proxy_gms_assistant_path(path, request, proxy_base="/gms-assistant")


@router.get("/gms-assistant", include_in_schema=False, response_class=HTMLResponse)
async def gms_assistant_root():
    """Local boot shell for the exact /gms-assistant URL (no redirect)."""
    return HTMLResponse(_gms_assistant_boot_shell())


# --- root-level compatibility routes (DEPRECATED) --------------------------
# The public chat document retains the upstream BrowserRouter pathname.
# All of its API/module resources are rewritten under /gms-assistant/.
# Other root aliases remain deprecated for old bookmarks.
_ASSISTANT_ROOT_SHIM_SUNSET = "Wed, 31 Dec 2025 23:59:59 GMT"
# 到期跟进：Sunset 已过期/临近时，先确认线上无根级路径流量
# （前端已核实无引用，仅存历史书签），再删除整个 root-level shim 段落。


def _deprecation_headers() -> dict[str, str]:
    return {
        "Deprecation": "true",
        "Sunset": _ASSISTANT_ROOT_SHIM_SUNSET,
        'Link': '</gms-assistant>; rel="successor-version"',
    }


@router.api_route(
    "/public/{path:path}",
    methods=["GET", "POST", "PUT", "PATCH", "DELETE", "OPTIONS"],
    include_in_schema=False,
)
async def proxy_gms_assistant_public(path: str, request: Request):
    if re.fullmatch(r"agents/[A-Za-z0-9_-]+/chat/?", path):
        return await _proxy_gms_assistant_path(
            f"public/{path}", request, proxy_base="/gms-assistant"
        )
    response = await _proxy_gms_assistant_path(f"public/{path}", request)
    response.headers.update(_deprecation_headers())
    return response


@router.api_route(
    "/assets/{path:path}",
    methods=["GET"],
    include_in_schema=False,
)
async def proxy_gms_assistant_assets(path: str, request: Request):
    response = await _proxy_gms_assistant_path(f"assets/{path}", request)
    response.headers.update(_deprecation_headers())
    return response


def _gms_assistant_dev_proxy_enabled() -> bool:
    """Vite dev-server proxy routes are dev-only.

    /@vite, /@react-refresh, /@id, /@fs, /src, /node_modules exist only to
    serve the Assistant's Vite DEVELOPMENT server. They pollute the root
    route namespace and must never be reachable in a production deployment;
    set GMS_ASSISTANT_DEV_PROXY=1 when developing against a dev upstream.
    """

    return os.getenv("GMS_ASSISTANT_DEV_PROXY", "").strip() == "1"


if _gms_assistant_dev_proxy_enabled():

    @router.api_route(
        "/@vite/{path:path}",
        methods=["GET"],
        include_in_schema=False,
    )
    async def proxy_gms_assistant_vite(path: str, request: Request):
        return await _proxy_gms_assistant_path(f"@vite/{path}", request)

    @router.api_route(
        "/@react-refresh",
        methods=["GET"],
        include_in_schema=False,
    )
    async def proxy_gms_assistant_react_refresh(request: Request):
        return await _proxy_gms_assistant_path("@react-refresh", request)

    @router.api_route(
        "/src/{path:path}",
        methods=["GET"],
        include_in_schema=False,
    )
    async def proxy_gms_assistant_src(path: str, request: Request):
        return await _proxy_gms_assistant_path(f"src/{path}", request)

    @router.api_route(
        "/node_modules/{path:path}",
        methods=["GET"],
        include_in_schema=False,
    )
    async def proxy_gms_assistant_node_modules(path: str, request: Request):
        return await _proxy_gms_assistant_path(f"node_modules/{path}", request)

    @router.api_route(
        "/@id/{path:path}",
        methods=["GET"],
        include_in_schema=False,
    )
    async def proxy_gms_assistant_vite_id(path: str, request: Request):
        return await _proxy_gms_assistant_path(f"@id/{path}", request)

    @router.api_route(
        "/@fs/{path:path}",
        methods=["GET"],
        include_in_schema=False,
    )
    async def proxy_gms_assistant_vite_fs(path: str, request: Request):
        return await _proxy_gms_assistant_path(f"@fs/{path}", request)


@router.api_route(
    "/api/public/{path:path}",
    methods=["GET", "POST", "PUT", "PATCH", "DELETE", "OPTIONS"],
    include_in_schema=False,
)
async def proxy_gms_assistant_public_api(path: str, request: Request):
    response = await _proxy_gms_assistant_path(f"api/public/{path}", request)
    response.headers.update(_deprecation_headers())
    return response
