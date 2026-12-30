"""Desktop/VNC routes - VNC status, start, stop, noVNC proxy, host validation."""

import asyncio
import ipaddress
import logging
import mimetypes
import socket
from contextlib import asynccontextmanager, suppress
from pathlib import Path
from urllib.parse import parse_qsl, quote, urlencode

import aiohttp
from fastapi import APIRouter, Body, Depends, Request, WebSocket
from fastapi.responses import JSONResponse, Response

from features.auth import (
    AUTH_COOKIE_NAME,
    CurrentUser,
    is_elevated,
    require_authenticated_user,
    require_elevated_admin,
    validate_websocket_request,
)
from features.system.host.clipboard import read_host_clipboard, write_host_clipboard
from features.system.host.novnc_access import novnc_access_service
from features.system.host.vnc import NOVNC_WEB_PORT, VNC_PORT, vnc_manager
from features.system.models import DesktopClipboardRequest, VNCStartRequest
from foundation.config import config_manager
from foundation.config.runtime_env import env_get
from foundation.net.outbound_aiohttp import create_async_http_session
from foundation.net.websocket_registry import (
    VNC_MAX_CONNECTIONS,
    WebSocketLimitExceededError,
    websocket_registry,
)
from foundation.ports import cluster as cluster_port
from foundation.ports.cluster import worker_record
from foundation.storage.cache import TTLCache
from foundation.task_runtime.tasks import run_in_bulkhead
from foundation.web.error_model import ApiError, record_internal_error
from foundation.web.responses import error_response, success_response


logger = logging.getLogger(__name__)

router = APIRouter()
_VNC_SSH_FAILURE = "SSH连接失败"


def _vnc_action_response(result: dict) -> JSONResponse:
    """SSH 建连失败是上游故障。其余 success=false 仍按原样 200 返回。"""
    if result.get("success") is False and result.get("error") == _VNC_SSH_FAILURE:
        return ApiError.upstream_failure(
            _VNC_SSH_FAILURE, service="ssh",
        ).to_response()
    return JSONResponse(content=result)

# 短暂缓存 VNC 状态；启动和停止操作会立即使缓存失效。
_vnc_status_cache = TTLCache(10.0, max_entries=1)
_NOVNC_ZH_CN_LOCALE = Path(__file__).with_name("novnc_zh_cn.json")
_NOVNC_ASSET_VERSION = "20261230-clipboard-bridge-v13"
_NOVNC_HTTP_REQUEST_TIMEOUT = aiohttp.ClientTimeout(total=30)
_NOVNC_MAX_BODY_BYTES = 8 * 1024 * 1024
_NOVNC_REDIRECT_STATUSES = {301, 302, 303, 307, 308}
_NOVNC_CGNAT = ipaddress.ip_network("100.64.0.0/10")
_NOVNC_METADATA_IP = ipaddress.ip_address("100.100.100.200")
_RFB_TCP_READ_SIZE = 256 * 1024
_RFB_TCP_SOCKET_BUF = 256 * 1024
_NOVNC_MIME_OVERRIDES = {
    ".html": "text/html; charset=utf-8",
    ".js": "application/javascript; charset=utf-8",
    ".mjs": "application/javascript; charset=utf-8",
    ".css": "text/css; charset=utf-8",
    ".json": "application/json; charset=utf-8",
    ".svg": "image/svg+xml",
    ".png": "image/png",
    ".ico": "image/x-icon",
    ".woff2": "font/woff2",
    ".woff": "font/woff",
    ".ttf": "font/ttf",
    ".mp3": "audio/mpeg",
    ".oga": "audio/ogg",
}

_NOVNC_RFB_VISIBILITY_PATCH = (
    b"\n;if (typeof RFB === 'function' && RFB.prototype) {\n"
    b"  RFB.prototype._gmsSetVisible = function (visible) {\n"
    b"    const paused = !visible;\n"
    b"    if (Boolean(this._gmsPaused) === paused) return;\n"
    b"    this._gmsPaused = paused;\n"
    b"    if (this._rfbConnectionState !== 'connected') return;\n"
    b"    if (paused) {\n"
    b"      if (this._supportsContinuousUpdates && this._enabledContinuousUpdates"
    b" && RFB.messages && RFB.messages.enableContinuousUpdates) {\n"
    b"        RFB.messages.enableContinuousUpdates(this._sock, false, 0, 0, this._fbWidth, this._fbHeight);\n"
    b"      }\n"
    b"      return;\n"
    b"    }\n"
    b"    if (this._supportsContinuousUpdates && RFB.messages && RFB.messages.enableContinuousUpdates) {\n"
    b"      this._enabledContinuousUpdates = true;\n"
    b"      RFB.messages.enableContinuousUpdates(this._sock, true, 0, 0, this._fbWidth, this._fbHeight);\n"
    b"    }\n"
    b"    if (RFB.messages && RFB.messages.fbUpdateRequest) {\n"
    b"      RFB.messages.fbUpdateRequest(this._sock, false, 0, 0, this._fbWidth, this._fbHeight);\n"
    b"    }\n"
    b"  };\n"
    b"}\n"
)

_NOVNC_UI_VISIBILITY_BRIDGE = (
    b"\n;if (typeof window !== 'undefined' && typeof UI !== 'undefined') {\n"
    b"  window.__gmsDesktopVisible = true;\n"
    # Only GMS same-origin embedded sessions are lifecycle-managed. Standalone
    # noVNC retains upstream protection when users leave its page.
    b"  if (window.frameElement && window.parent.location.origin === window.location.origin) {\n"
    b"    const clearLeaveGuard = function () {\n"
    b"      if (typeof UI.handleBeforeUnload === 'function') {\n"
    b"        window.removeEventListener('beforeunload', UI.handleBeforeUnload);\n"
    b"      }\n"
    b"    };\n"
    b"    if (typeof UI.updateBeforeUnload === 'function') UI.updateBeforeUnload = clearLeaveGuard;\n"
    b"    clearLeaveGuard();\n"
    b"    let disposed = false;\n"
    b"    let manualDisconnect = false;\n"
    b"    const originalDisconnect = UI.disconnect;\n"
    b"    if (typeof originalDisconnect === 'function') UI.disconnect = function (...args) {\n"
    b"      manualDisconnect = true;\n"
    b"      return originalDisconnect.apply(this, args);\n"
    b"    };\n"
    b"    window.__gmsReportNovncState = function (state) {\n"
    b"      if (disposed) return;\n"
    b"      if (state === 'connected') manualDisconnect = false;\n"
    b"      if (state === 'disconnected') {\n"
    b"        UI.inhibitReconnect = true;\n"
    b"        clearTimeout(UI.reconnectCallback);\n"
    b"        UI.reconnectCallback = null;\n"
    b"      }\n"
    b"      window.parent.postMessage({type: 'gms-novnc-state', state, manual: manualDisconnect}, window.location.origin);\n"
    b"    };\n"
    b"    window.__gmsDisposeNovnc = function () {\n"
    b"      if (disposed) return;\n"
    b"      disposed = true;\n"
    b"      clearLeaveGuard();\n"
    b"      UI.inhibitReconnect = true;\n"
    b"      clearTimeout(UI.reconnectCallback);\n"
    b"      UI.reconnectCallback = null;\n"
    b"      if (typeof window.__gmsCleanupClipboardTimers === 'function') {\n"
    b"        try { window.__gmsCleanupClipboardTimers(); } catch (_) {}\n"
    b"      }\n"
    b"      if (UI.rfb && typeof UI.disconnect === 'function') UI.disconnect();\n"
    b"    };\n"
    b"  }\n"
    b"  let gmsPushWaiters = Object.create(null);\n"
    b"  let gmsLastPushedText = null;\n"
    b"  let gmsPendingLocalCopy = null;\n"
    b"  const gmsWriteLocalClipboard = function (text) {\n"
    b"    if (typeof text !== 'string' || !text) return;\n"
    b"    gmsLastPushedText = text;\n"
    b"    const box = document.getElementById('noVNC_clipboard_text');\n"
    b"    if (box) box.value = text;\n"
    b"    const fallbackCopy = function () {\n"
    b"      const prev = document.activeElement;\n"
    b"      const ta = document.createElement('textarea');\n"
    b"      ta.value = text;\n"
    b"      ta.setAttribute('readonly', '');\n"
    b"      ta.style.cssText = 'position:fixed;left:0;top:0;width:1px;height:1px;opacity:0;pointer-events:none;';\n"
    b"      document.body.appendChild(ta);\n"
    b"      ta.focus({preventScroll: true});\n"
    b"      ta.select();\n"
    b"      let copied = false;\n"
    b"      try { copied = Boolean(document.execCommand('copy')); } catch (_) {}\n"
    b"      document.body.removeChild(ta);\n"
    b"      const target = (UI.rfb && UI.rfb._canvas) || prev;\n"
    b"      if (target && typeof target.focus === 'function') {\n"
    b"        try { target.focus({preventScroll: true}); } catch (_) {}\n"
    b"      }\n"
    b"      gmsPendingLocalCopy = copied ? null : text;\n"
    b"    };\n"
    b"    if (!document.hasFocus()) {\n"
    b"      gmsPendingLocalCopy = text;\n"
    b"      return;\n"
    b"    }\n"
    b"    if (window.isSecureContext && navigator.clipboard && typeof navigator.clipboard.writeText === 'function') {\n"
    b"      gmsPendingLocalCopy = null;\n"
    b"      navigator.clipboard.writeText(text).catch(fallbackCopy);\n"
    b"      return;\n"
    b"    }\n"
    b"    fallbackCopy();\n"
    b"  };\n"
    b"  window.addEventListener('message', function (event) {\n"
    b"    if (event.origin !== window.location.origin || event.source !== window.parent) return;\n"
    b"    if (!event.data) return;\n"
    b"    if (event.data.type === 'gms-novnc-visibility') {\n"
    b"      window.__gmsDesktopVisible = Boolean(event.data.visible);\n"
    b"      if (UI.rfb && typeof UI.rfb._gmsSetVisible === 'function') {\n"
    b"        UI.rfb._gmsSetVisible(window.__gmsDesktopVisible);\n"
    b"      }\n"
    b"      return;\n"
    b"    }\n"
    b"    if (event.data.type === 'gms-novnc-clipboard-set' && typeof event.data.text === 'string') {\n"
    b"      gmsLastPushedText = event.data.text;\n"
    b"      if (UI.rfb && typeof UI.rfb.clipboardPasteFrom === 'function') {\n"
    b"        UI.rfb.clipboardPasteFrom(event.data.text);\n"
    b"      }\n"
    b"      const box = document.getElementById('noVNC_clipboard_text');\n"
    b"      if (box) box.value = event.data.text;\n"
    b"      return;\n"
    b"    }\n"
    b"    if (event.data.type === 'gms-novnc-clipboard-push-ack' && event.data.reqId) {\n"
    b"      const done = gmsPushWaiters[event.data.reqId];\n"
    b"      if (done) {\n"
    b"        delete gmsPushWaiters[event.data.reqId];\n"
    b"        done();\n"
    b"      }\n"
    b"      return;\n"
    b"    }\n"
    b"    if (event.data.type === 'gms-novnc-clipboard-write-local' && typeof event.data.text === 'string') {\n"
    b"      gmsWriteLocalClipboard(event.data.text);\n"
    b"    }\n"
    b"  });\n"
    b"  if (window.frameElement && window.parent.location.origin === window.location.origin) {\n"
    b"    let pullTimer = null;\n"
    b"    let pullFollowupTimer = null;\n"
    b"    let reqSeq = 0;\n"
    b"    let ctrlDown = false;\n"
    b"    let shiftDown = false;\n"
    b"    let replayingPaste = false;\n"
    b"    let pointerDownX = 0;\n"
    b"    let pointerDownY = 0;\n"
    b"    let lastContextMenuAt = 0;\n"
    b"    window.__gmsCleanupClipboardTimers = function () {\n"
    b"      clearTimeout(pullTimer);\n"
    b"      clearTimeout(pullFollowupTimer);\n"
    b"      pullTimer = null;\n"
    b"      pullFollowupTimer = null;\n"
    b"      Object.keys(gmsPushWaiters).forEach(function (id) {\n"
    b"        const done = gmsPushWaiters[id];\n"
    b"        delete gmsPushWaiters[id];\n"
    b"        if (typeof done === 'function') done();\n"
    b"      });\n"
    b"    };\n"
    b"    const pushText = function (text, waitAck) {\n"
    b"      if (typeof text !== 'string' || !text) return Promise.resolve();\n"
    b"      if (text === gmsLastPushedText && !waitAck) return Promise.resolve();\n"
    b"      const changed = text !== gmsLastPushedText;\n"
    b"      gmsLastPushedText = text;\n"
    b"      if (UI.rfb && typeof UI.rfb.clipboardPasteFrom === 'function') {\n"
    b"        try { UI.rfb.clipboardPasteFrom(text); } catch (_) {}\n"
    b"      }\n"
    b"      if (!waitAck) {\n"
    b"        window.parent.postMessage({type: 'gms-novnc-clipboard-push', text}, window.location.origin);\n"
    b"        return Promise.resolve();\n"
    b"      }\n"
    b"      const reqId = 'p' + (++reqSeq);\n"
    b"      return new Promise(function (resolve) {\n"
    b"        const timer = setTimeout(function () {\n"
    b"          delete gmsPushWaiters[reqId];\n"
    b"          resolve();\n"
    b"        }, 450);\n"
    b"        gmsPushWaiters[reqId] = function () {\n"
    b"          clearTimeout(timer);\n"
    b"          resolve();\n"
    b"        };\n"
    b"        window.parent.postMessage(\n"
    b"          {type: 'gms-novnc-clipboard-push', text, reqId, force: changed},\n"
    b"          window.location.origin\n"
    b"        );\n"
    b"      });\n"
    b"    };\n"
    b"    const sendRemoteKeyCombo = function (keysym, code, withCtrl, withShift, onDone) {\n"
    b"      if (!UI.rfb || typeof UI.rfb.sendKey !== 'function') {\n"
    b"        if (typeof onDone === 'function') onDone();\n"
    b"        return;\n"
    b"      }\n"
    b"      const wantCtrl = Boolean(withCtrl);\n"
    b"      const wantShift = Boolean(withShift);\n"
    b"      replayingPaste = true;\n"
    b"      if (wantCtrl) UI.rfb.sendKey(0xFFE3, 'ControlLeft', true);\n"
    b"      if (wantShift) UI.rfb.sendKey(0xFFE1, 'ShiftLeft', true);\n"
    b"      setTimeout(function () {\n"
    b"        try {\n"
    b"          UI.rfb.sendKey(keysym, code, true);\n"
    b"        } catch (_) {}\n"
    b"        setTimeout(function () {\n"
    b"          try {\n"
    b"            UI.rfb.sendKey(keysym, code, false);\n"
    b"          } catch (_) {}\n"
    b"          setTimeout(function () {\n"
    b"            try {\n"
    b"              if (wantShift && !shiftDown) UI.rfb.sendKey(0xFFE1, 'ShiftLeft', false);\n"
    b"              if (wantCtrl && !ctrlDown) UI.rfb.sendKey(0xFFE3, 'ControlLeft', false);\n"
    b"            } finally {\n"
    b"              replayingPaste = false;\n"
    b"              if (typeof onDone === 'function') onDone();\n"
    b"            }\n"
    b"          }, 15);\n"
    b"        }, 20);\n"
    b"      }, (wantCtrl || wantShift) ? 15 : 0);\n"
    b"    };\n"
    b"    const sendRemotePasteKeys = function (withShift) {\n"
    b"      sendRemoteKeyCombo(withShift ? 0x0056 : 0x0076, 'KeyV', true, withShift);\n"
    b"    };\n"
    b"    const scheduleRemotePull = function (forceFirst, includePrimary, syncTerminalPrimary) {\n"
    b"      const firstForce = forceFirst !== false;\n"
    b"      const wantPrimary = Boolean(includePrimary);\n"
    b"      const wantTerminalPrimary = Boolean(syncTerminalPrimary);\n"
    b"      clearTimeout(pullTimer);\n"
    b"      clearTimeout(pullFollowupTimer);\n"
    b"      pullTimer = setTimeout(function () {\n"
    b"        window.parent.postMessage({type: 'gms-novnc-clipboard-pull', force: firstForce, includePrimary: wantPrimary, syncTerminalPrimary: wantTerminalPrimary}, window.location.origin);\n"
    b"      }, 90);\n"
    b"      pullFollowupTimer = setTimeout(function () {\n"
    b"        window.parent.postMessage({type: 'gms-novnc-clipboard-pull', force: false, includePrimary: wantPrimary, syncTerminalPrimary: wantTerminalPrimary}, window.location.origin);\n"
    b"      }, 300);\n"
    b"    };\n"
    b"    const flushPendingLocalCopy = function () {\n"
    b"      if (!gmsPendingLocalCopy || !document.hasFocus()) return false;\n"
    b"      const pending = gmsPendingLocalCopy;\n"
    b"      gmsPendingLocalCopy = null;\n"
    b"      gmsWriteLocalClipboard(pending);\n"
    b"      return true;\n"
    b"    };\n"
    b"    const syncLocalToRemote = function () {\n"
    b"      if (flushPendingLocalCopy()) return;\n"
    b"      if (!window.isSecureContext || !navigator.clipboard || typeof navigator.clipboard.readText !== 'function') return;\n"
    b"      if (!document.hasFocus()) return;\n"
    b"      navigator.clipboard.readText().then(function (text) {\n"
    b"        if (typeof text === 'string' && text) pushText(text, false);\n"
    b"      }).catch(function () {});\n"
    b"    };\n"
    b"    window.__gmsAttachClipboardBridge = function () {\n"
    b"      if (!UI.rfb || UI.rfb.__gmsClipboardAttached) return;\n"
    b"      UI.rfb.__gmsClipboardAttached = true;\n"
    b"      UI.rfb.addEventListener('clipboard', function (ev) {\n"
    b"        const text = ev && ev.detail && typeof ev.detail.text === 'string' ? ev.detail.text : '';\n"
    b"        if (!text) return;\n"
    b"        gmsWriteLocalClipboard(text);\n"
    b"        window.parent.postMessage({type: 'gms-novnc-clipboard-remote', text}, window.location.origin);\n"
    b"      });\n"
    b"    };\n"
    b"    if (UI.rfb) window.__gmsAttachClipboardBridge();\n"
    b"    window.addEventListener('focus', syncLocalToRemote);\n"
    b"    window.addEventListener('blur', function () { ctrlDown = false; shiftDown = false; });\n"
    b"    window.addEventListener('pointerdown', function (ev) {\n"
    b"      if (ev && ev.button === 0) {\n"
    b"        pointerDownX = Number(ev.clientX) || 0;\n"
    b"        pointerDownY = Number(ev.clientY) || 0;\n"
    b"      }\n"
    b"      setTimeout(syncLocalToRemote, 0);\n"
    b"    }, true);\n"
    b"    window.addEventListener('pointerup', function (ev) {\n"
    b"      if (!ev || ev.button !== 0) return;\n"
    b"      const dx = (Number(ev.clientX) || 0) - pointerDownX;\n"
    b"      const dy = (Number(ev.clientY) || 0) - pointerDownY;\n"
    b"      const isSelection = (Number(ev.detail) || 0) >= 2 || (dx * dx + dy * dy) >= 16;\n"
    b"      const afterContextMenu = (Date.now() - lastContextMenuAt) < 10000;\n"
    b"      if (isSelection || afterContextMenu) {\n"
    b"        if (afterContextMenu) lastContextMenuAt = 0;\n"
    b"        scheduleRemotePull(false, false, isSelection);\n"
    b"      }\n"
    b"    }, true);\n"
    b"    window.addEventListener('contextmenu', function () {\n"
    b"      lastContextMenuAt = Date.now();\n"
    b"      syncLocalToRemote();\n"
    b"    }, true);\n"
    b"    window.addEventListener('mouseenter', syncLocalToRemote);\n"
    b"    window.addEventListener('paste', function (ev) {\n"
    b"      const text = ev && ev.clipboardData ? ev.clipboardData.getData('text/plain') : '';\n"
    b"      if (text) pushText(text, false);\n"
    b"    }, true);\n"
    b"    window.addEventListener('keydown', function (ev) {\n"
    b"      ctrlDown = Boolean(ev.ctrlKey);\n"
    b"      shiftDown = Boolean(ev.shiftKey);\n"
    b"      if (replayingPaste) return;\n"
    b"      const isV = ev.code === 'KeyV' || ev.key === 'v' || ev.key === 'V';\n"
    b"      const isInsert = ev.code === 'Insert' || ev.key === 'Insert';\n"
    b"      const isC = ev.code === 'KeyC' || ev.key === 'c' || ev.key === 'C';\n"
    b"      const isCopyOrCut = isC || ev.code === 'KeyX' || ev.key === 'x' || ev.key === 'X';\n"
    b"      const isShiftInsertPaste = !ev.altKey && !ev.ctrlKey && !ev.metaKey && ev.shiftKey && isInsert;\n"
    b"      if ((!ev.altKey && (ev.ctrlKey || ev.metaKey) && isV) || isShiftInsertPaste) {\n"
    b"        if (UI.rfb && typeof UI.rfb.sendKey === 'function' && window.isSecureContext && navigator.clipboard && typeof navigator.clipboard.readText === 'function') {\n"
    b"          const withShift = Boolean(ev.shiftKey);\n"
    b"          ev.preventDefault();\n"
    b"          ev.stopPropagation();\n"
    b"          navigator.clipboard.readText().then(function (text) {\n"
    b"            if (typeof text === 'string' && text) {\n"
    b"              return pushText(text, true);\n"
    b"            }\n"
    b"          }).catch(function () {}).then(function () {\n"
    b"            if (isShiftInsertPaste) {\n"
    b"              sendRemoteKeyCombo(0xFF63, 'Insert', false, true);\n"
    b"            } else {\n"
    b"              sendRemotePasteKeys(withShift);\n"
    b"            }\n"
    b"          });\n"
    b"          return;\n"
    b"        }\n"
    b"        syncLocalToRemote();\n"
    b"      } else if (!ev.altKey && (ev.ctrlKey || ev.metaKey) && (isCopyOrCut || isInsert)) {\n"
    b"        if (ev.shiftKey && isC && UI.rfb && typeof UI.rfb.sendKey === 'function') {\n"
    b"          ev.preventDefault();\n"
    b"          ev.stopPropagation();\n"
    b"          sendRemoteKeyCombo(0x0043, 'KeyC', true, true, function () {\n"
    b"            scheduleRemotePull(true, true);\n"
    b"          });\n"
    b"          return;\n"
    b"        }\n"
    b"        scheduleRemotePull(true, Boolean(ev.shiftKey || isInsert));\n"
    b"      }\n"
    b"    }, true);\n"
    b"    window.addEventListener('keyup', function (ev) {\n"
    b"      ctrlDown = Boolean(ev.ctrlKey);\n"
    b"      shiftDown = Boolean(ev.shiftKey);\n"
    b"      if (replayingPaste && (ev.key === 'Control' || ev.key === 'Shift' || ev.code === 'ControlLeft' || ev.code === 'ControlRight' || ev.code === 'ShiftLeft' || ev.code === 'ShiftRight')) {\n"
    b"        ev.preventDefault();\n"
    b"        ev.stopPropagation();\n"
    b"      }\n"
    b"    }, true);\n"
    b"  }\n"
    b"}\n"
)


class _NovncProxyError(Exception):
    """Upstream noVNC response that must not be forwarded."""


def _novnc_ip_allowed(ip: ipaddress.IPv4Address | ipaddress.IPv6Address) -> bool:
    """Allow LAN, VPN and public unicast; reject loopback and metadata."""

    if (
        ip.is_loopback
        or ip.is_link_local
        or ip.is_multicast
        or ip.is_unspecified
        or ip.is_reserved
        or ip == _NOVNC_METADATA_IP
    ):
        return False
    if isinstance(ip, ipaddress.IPv4Address) and ip in _NOVNC_CGNAT:
        return True
    return bool(ip.is_private or ip.is_global)


def pin_novnc_host(address: str, port: int) -> str:
    """Resolve a Worker desktop address and return one safe literal.

    Workers can register any IP. Proxying that value reaches the Controller's
    loopback and link-local metadata addresses (169.254.169.254 is private
    but link-local). The returned literal is what the HTTP client connects
    to, so a later DNS answer cannot move the request.
    """

    raw = str(address or "").strip()
    if not raw or any(char in raw for char in " \t\r\n/\\?#@"):
        raise ValueError("Worker 桌面地址无效")
    if port < 1 or port > 65535:
        raise ValueError("Worker noVNC 端口无效")
    try:
        infos = socket.getaddrinfo(raw, port, type=socket.SOCK_STREAM)
    except OSError as exc:
        raise ValueError("Worker 桌面地址无法解析") from exc
    pinned: list[ipaddress.IPv4Address | ipaddress.IPv6Address] = []
    for info in infos:
        try:
            parsed = ipaddress.ip_address(str(info[4][0]).split("%", 1)[0])
        except ValueError as exc:
            raise ValueError("Worker 桌面地址无法解析") from exc
        candidate = getattr(parsed, "ipv4_mapped", None) or parsed
        if not _novnc_ip_allowed(candidate):
            logger.warning("Rejected noVNC upstream address %s", raw)
            raise ValueError("Worker 桌面地址不在允许范围内")
        pinned.append(candidate)
    if not pinned:
        raise ValueError("Worker 桌面地址无法解析")
    chosen = sorted(pinned, key=str)[0]
    if isinstance(chosen, ipaddress.IPv6Address):
        return f"[{chosen}]"
    return str(chosen)


async def _read_novnc_body(response) -> bytes:
    if response.status in _NOVNC_REDIRECT_STATUSES:
        raise _NovncProxyError("noVNC 上游返回了重定向，已拒绝跟随")
    total = 0
    chunks: list[bytes] = []
    async for chunk in response.content.iter_chunked(64 * 1024):
        total += len(chunk)
        if total > _NOVNC_MAX_BODY_BYTES:
            raise _NovncProxyError("noVNC 响应超过大小限制")
        chunks.append(chunk)
    return b"".join(chunks)


def create_novnc_client_session() -> aiohttp.ClientSession:
    """Create the application-wide noVNC upstream connection pool."""

    connector = aiohttp.TCPConnector(
        limit=128,
        limit_per_host=32,
        ttl_dns_cache=300,
    )
    return create_async_http_session(
        connector=connector,
        # WebSocket relays are long-lived. Individual HTTP asset requests use
        # the bounded timeout above while sharing this keep-alive pool.
        timeout=aiohttp.ClientTimeout(
            total=None,
            connect=10,
            sock_connect=10,
            sock_read=None,
        ),
    )


@asynccontextmanager
async def novnc_client_session(connection: Request | WebSocket):
    """Yield the lifespan-owned pool, with a safe fallback for isolated tests."""

    session = getattr(connection.app.state, "novnc_client_session", None)
    if session is not None and not session.closed:
        yield session
        return
    async with create_novnc_client_session() as fallback:
        yield fallback


def novnc_locale_override(path: str) -> bytes | None:
    """Return the platform's Simplified Chinese noVNC locale when requested."""
    if path.lstrip("/") != "app/locale/zh.json":
        return None
    return _NOVNC_ZH_CN_LOCALE.read_bytes()


def novnc_asset_override(path: str, body: bytes) -> bytes:
    """Patch noVNC assets that need a platform-specific cache version."""
    normalized = path.lstrip("/") or "vnc.html"
    version = _NOVNC_ASSET_VERSION.encode()
    if normalized == "vnc.html":
        return body.replace(
            b'from "./app/ui.js";',
            b'from "./app/ui.js?gms_asset=' + version + b'";',
            1,
        )
    if normalized == "app/ui.js":
        body = body.replace(
            b'from "../core/rfb.js";',
            b'from "../core/rfb.js?gms_asset=' + version + b'";',
            1,
        )
        body = body.replace(
            b'UI.rfb.addEventListener("connect", UI.connectFinished);',
            b'UI.rfb.addEventListener("connect", function (ev) { '
            b'UI.connectFinished(ev); '
            b'window.__gmsAttachClipboardBridge?.(); '
            b'window.__gmsReportNovncState?.("connected"); '
            b'if (window.__gmsDesktopVisible === false && UI.rfb && UI.rfb._gmsSetVisible) '
            b'{ UI.rfb._gmsSetVisible(false); } '
            b'});',
            1,
        )
        body = body.replace(
            b'UI.rfb.addEventListener("disconnect", UI.disconnectFinished);',
            b'UI.rfb.addEventListener("disconnect", function (ev) { '
            b'window.__gmsReportNovncState?.("disconnected"); UI.disconnectFinished(ev); });',
            1,
        )
        if b"UI" in body and b"gms-novnc-visibility" not in body:
            body += _NOVNC_UI_VISIBILITY_BRIDGE
        return body
    if normalized == "core/rfb.js":
        body = body.replace(
            b'import Keyboard from "./input/keyboard.js";',
            b'import Keyboard from "./input/keyboard.js?gms_asset=' + version + b'";',
            1,
        )
        body = body.replace(
            b'from "./clipboard.js";',
            b'from "./clipboard.js?gms_asset=' + version + b'";',
            1,
        )
        # 隐藏桌面（切页或非聚焦分屏）时暂停 FBUR，保留 WebSocket 会话秒恢复。
        body = body.replace(
            b"if (ret && !this._enabledContinuousUpdates) {",
            b"if (ret && !this._enabledContinuousUpdates && !this._gmsPaused) {",
            1,
        )
        # RFB.focus() 须防 iframe 抢焦点：自动路径（连接完成、_focusCanvas）
        # 仅在本窗口已持有焦点时执行；显式点击路径必须绕过该守卫。
        for focus_call in (b"this._canvas.focus(options);", b"this._canvas.focus();"):
            body = body.replace(
                focus_call,
                b"if (window.self === window.top || document.hasFocus()) { " + focus_call + b" }",
                1,
            )
        # 显式点击/触摸焦点：改为直接落点 _canvas。
        for focus_call in (b"this.focus({ preventScroll: true });", b"this.focus();"):
            body = body.replace(focus_call, focus_call.replace(b"this.focus", b"this._canvas.focus"), 1)
        if b"_gmsSetVisible" not in body:
            body += _NOVNC_RFB_VISIBILITY_PATCH
        return body
    if normalized == "core/input/keyboard.js":
        return body.replace(
            b'from "./util.js";',
            b'from "./util.js?gms_asset=' + version + b'";',
            1,
        )
    if normalized == "core/input/util.js":
        return body.replace(
            b'from "./domkeytable.js";',
            b'from "./domkeytable.js?gms_asset=' + version + b'";',
            1,
        )
    if normalized == "core/input/domkeytable.js":
        # 两个 Enter 键统一发 XK_Return，避免 x11vnc 下小键盘 Enter 被映射成 XK_KP_Enter。
        return body.replace(
            b'addNumpad("Enter", KeyTable.XK_Return, KeyTable.XK_KP_Enter);',
            b'addStandard("Enter", KeyTable.XK_Return);',
            1,
        )
    if normalized == "core/clipboard.js":
        return body.replace(
            b"if (!this._isAvailable) return false;",
            b"if (!this._isAvailable || !document.hasFocus()) return false;",
            1,
        )
    return body


def _invalidate_vnc_status_cache() -> None:
    _vnc_status_cache.clear()


def _authorized_vnc_target(worker_id: str = "") -> tuple[str, str, str]:
    """Return host connection, SSH password, and VNC password from server state."""


    config = config_manager.load_config()
    cluster = cluster_port.get_cluster_service()
    normalized = str(worker_id or "").strip() or cluster.config.local_worker_id
    if normalized == cluster.config.local_worker_id:
        host = (
            f"{config_manager.get_ubuntu_user(config)}@"
            f"{config_manager.get_ubuntu_host(config) or 'localhost'}"
        )
        return host, str(config.get("ubuntu_pswd") or ""), str(config.get("vnc_password") or "")

    worker = worker_record(cluster, normalized)
    if not worker or worker.get("status") not in {"online", "busy", "draining"}:
        raise ValueError("所选 Worker 不在线")
    address = str(worker.get("address") or worker.get("hostname") or "").strip()
    user = str((worker.get("capabilities") or {}).get("ssh_user") or "").strip()
    if not address or not user:
        raise ValueError("Worker 缺少 SSH 连接元数据")
    password = config_manager.find_device_host_password(f"{user}@{address}", config) or ""
    return f"{user}@{address}", password, ""

def default_novnc_upstream_http() -> str:
    return f"http://127.0.0.1:{NOVNC_WEB_PORT}"


# noVNC upstream URLs
NOVNC_UPSTREAM_HTTP = env_get("GMS_NOVNC_UPSTREAM", default_novnc_upstream_http()).rstrip("/")
NOVNC_UPSTREAM_WS = NOVNC_UPSTREAM_HTTP.replace("http://", "ws://", 1).replace("https://", "wss://", 1)


class _NovncWorkerUnavailableError(ValueError):
    """A registered Worker is temporarily unavailable."""


def _cluster_novnc_upstream(worker_id: str) -> str:

    cluster = cluster_port.get_cluster_service()
    worker = worker_record(cluster, worker_id)
    if not cluster.effective_enabled or not worker:
        raise ValueError("Worker 不存在或集群模式未启用")
    if worker.get("status") not in {"online", "busy", "draining"}:
        raise _NovncWorkerUnavailableError("Worker 不在线")
    address = str(worker.get("address") or worker.get("hostname") or "").strip()
    if not address:
        raise ValueError("Worker 缺少桌面地址")
    try:
        port = int((worker.get("capabilities") or {}).get("novnc_port") or NOVNC_WEB_PORT)
    except (TypeError, ValueError) as exc:
        raise ValueError("Worker noVNC 端口无效") from exc
    return f"http://{pin_novnc_host(address, port)}:{port}"


def _upstream_query_string(query_string: bytes) -> str:
    values = parse_qsl(
        query_string.decode("utf-8", errors="ignore"),
        keep_blank_values=True,
    )
    return urlencode(
        [(key, value) for key, value in values if key != "access_token"]
    )


def build_novnc_upstream_url(path: str, query_string: bytes = b"") -> str:
    upstream_path = path.lstrip("/") or "vnc.html"
    url = f"{NOVNC_UPSTREAM_HTTP}/{upstream_path}"
    upstream_query = _upstream_query_string(query_string)
    if upstream_query:
        url = f"{url}?{upstream_query}"
    return url


def _novnc_worker_scope(worker_id: str = "", *, validate_remote: bool = True) -> str:

    cluster = cluster_port.get_cluster_service()
    normalized = str(worker_id or "").strip() or cluster.config.local_worker_id
    if validate_remote and normalized != cluster.config.local_worker_id:
        _cluster_novnc_upstream(normalized)
    return normalized


def _valid_novnc_access(
    connection: Request | WebSocket,
    user: CurrentUser | None,
    worker_id: str,
) -> bool:
    if user is None or not is_elevated(connection):
        return False
    return novnc_access_service.validate(
        str(connection.query_params.get("access_token") or ""),
        user,
        str(connection.cookies.get(AUTH_COOKIE_NAME) or ""),
        worker_id,
    )


def _novnc_entry_path(path: str) -> bool:
    return path.lstrip("/") in {"", "vnc.html"}


def _requested_novnc_subprotocol(websocket: WebSocket) -> str | None:
    requested = {
        item.strip()
        for item in websocket.headers.get("sec-websocket-protocol", "").split(",")
        if item.strip()
    }
    return "binary" if "binary" in requested else None


def _configure_rfb_socket(sock) -> None:
    """Disable Nagle and expand buffers on interactive RFB TCP sockets."""
    if sock is None:
        return
    with suppress(OSError, AttributeError):
        sock.setsockopt(socket.IPPROTO_TCP, socket.TCP_NODELAY, 1)
    with suppress(OSError, AttributeError):
        sock.setsockopt(socket.SOL_SOCKET, socket.SO_RCVBUF, _RFB_TCP_SOCKET_BUF)
        sock.setsockopt(socket.SOL_SOCKET, socket.SO_SNDBUF, _RFB_TCP_SOCKET_BUF)


def _enable_aiohttp_ws_nodelay(upstream) -> None:
    """Apply TCP_NODELAY to an established aiohttp client WebSocket transport."""
    writer = getattr(upstream, "_writer", None)
    transport = getattr(writer, "transport", None)
    sock = transport.get_extra_info("socket") if transport is not None else None
    _configure_rfb_socket(sock)


def _local_direct_rfb_enabled() -> bool:
    """Use direct local TCP->RFB bridging when pointing at default local VNC."""
    if default_novnc_upstream_http() != NOVNC_UPSTREAM_HTTP:
        return False
    flag = str(env_get("GMS_NOVNC_DIRECT_RFB", "1") or "1").strip().lower()
    return flag not in {"0", "false", "no", "off"}


def _read_local_novnc_asset(path: str) -> tuple[bytes, str] | None:
    """Read local noVNC static files directly, bypassing websockify's HTTP server."""
    if default_novnc_upstream_http() != NOVNC_UPSTREAM_HTTP:
        return None
    web_dir = vnc_manager._find_local_novnc_web_dir()
    if not web_dir:
        return None
    normalized = path.lstrip("/") or "vnc.html"
    root = Path(web_dir).resolve()
    try:
        target = (root / normalized).resolve()
    except OSError:
        return None
    if not target.is_relative_to(root) or not target.is_file():
        return None
    try:
        if target.stat().st_size > _NOVNC_MAX_BODY_BYTES:
            raise _NovncProxyError("noVNC 响应超过大小限制")
        body = target.read_bytes()
    except OSError:
        return None
    suffix = target.suffix.lower()
    media_type = _NOVNC_MIME_OVERRIDES.get(suffix) or mimetypes.guess_type(target.name)[0] or "application/octet-stream"
    return novnc_asset_override(normalized, body), media_type


async def _relay_novnc_tcp(
    websocket: WebSocket,
    reader: asyncio.StreamReader,
    writer: asyncio.StreamWriter,
) -> None:
    """Bridge browser WebSocket directly to the local RFB TCP stream."""

    async def client_to_tcp():
        while True:
            message = await websocket.receive()
            if message.get("type") == "websocket.disconnect":
                return "client"
            payload = message.get("bytes")
            if payload is None and message.get("text") is not None:
                payload = message["text"].encode("utf-8")
            if payload:
                writer.write(payload)
                await writer.drain()

    async def tcp_to_client():
        while True:
            chunk = await reader.read(_RFB_TCP_READ_SIZE)
            if not chunk:
                return "upstream"
            await websocket.send_bytes(chunk)

    tasks = [
        asyncio.create_task(client_to_tcp()),
        asyncio.create_task(tcp_to_client()),
    ]
    done, pending = await asyncio.wait(tasks, return_when=asyncio.FIRST_COMPLETED)
    for task in pending:
        task.cancel()
    await asyncio.gather(*pending, return_exceptions=True)
    results = await asyncio.gather(*done, return_exceptions=True)
    with suppress(Exception):
        writer.close()
        await writer.wait_closed()
    if "upstream" in results:
        with suppress(Exception):
            await websocket.close(code=1000)


async def _bridge_local_rfb_tcp(websocket: WebSocket, host: str = "127.0.0.1", port: int = VNC_PORT) -> None:
    """Connect directly to the local VNC server's RFB TCP port and relay frames."""
    reader, writer = await asyncio.wait_for(
        asyncio.open_connection(host, port, limit=_RFB_TCP_READ_SIZE),
        timeout=10.0,
    )
    _configure_rfb_socket(writer.get_extra_info("socket"))
    await _relay_novnc_tcp(websocket, reader, writer)


async def _relay_novnc_websockets(websocket: WebSocket, upstream) -> None:
    """Relay noVNC frames and finish the downstream socket gracefully."""

    async def client_to_upstream():
        while True:
            message = await websocket.receive()
            if message.get("type") == "websocket.disconnect":
                await upstream.close()
                return "client"
            if message.get("bytes") is not None:
                await upstream.send_bytes(message["bytes"])
            elif message.get("text") is not None:
                await upstream.send_str(message["text"])

    async def upstream_to_client():
        async for message in upstream:
            if message.type == aiohttp.WSMsgType.BINARY:
                await websocket.send_bytes(message.data)
            elif message.type == aiohttp.WSMsgType.TEXT:
                await websocket.send_text(message.data)
            elif message.type in (
                aiohttp.WSMsgType.CLOSE,
                aiohttp.WSMsgType.CLOSED,
                aiohttp.WSMsgType.ERROR,
            ):
                break
        return "upstream"

    tasks = [
        asyncio.create_task(client_to_upstream()),
        asyncio.create_task(upstream_to_client()),
    ]
    done, pending = await asyncio.wait(tasks, return_when=asyncio.FIRST_COMPLETED)
    for task in pending:
        task.cancel()
    await asyncio.gather(*pending, return_exceptions=True)
    results = await asyncio.gather(*done)
    if "upstream" in results:
        close_code = getattr(upstream, "close_code", None)
        if not isinstance(close_code, int) or close_code in {1005, 1006}:
            close_code = 1000
        with suppress(Exception):
            await websocket.close(code=close_code)


def _bounded_novnc_level(raw, default: int) -> str:
    try:
        value = int(raw)
    except (TypeError, ValueError):
        return str(default)
    return str(min(9, max(0, value)))


# ==================== VNC Routes ====================

@router.post("/api/desktop/novnc/access")
async def create_novnc_access(
    request: Request,
    req: dict | None = Body(default=None),
    admin: CurrentUser = Depends(require_elevated_admin),
):
    """Issue a short-lived grant bound to this admin session and one Worker."""

    payload = req or {}
    try:
        worker_id = _novnc_worker_scope(str(payload.get("worker_id") or ""))
    except _NovncWorkerUnavailableError as exc:
        raise ApiError('DEPENDENCY_UNAVAILABLE', str(exc)) from exc
    except ValueError as exc:
        raise ApiError.conflict(str(exc)) from exc
    session_token = str(request.cookies.get(AUTH_COOKIE_NAME) or "")
    try:
        access_token, expires_at = novnc_access_service.issue(
            admin,
            session_token,
            worker_id,
        )
    except ValueError as exc:
        raise ApiError.unauthenticated(str(exc)) from exc

    local_worker_id = cluster_port.get_cluster_service().config.local_worker_id
    is_local = worker_id == local_worker_id
    if is_local:
        socket_path = f"websockify?access_token={quote(access_token)}"
        entry_path = "/novnc/vnc.html"
    else:
        encoded_worker = quote(worker_id, safe="")
        socket_path = (
            f"cluster/novnc/{encoded_worker}/websockify"
            f"?access_token={quote(access_token)}"
        )
        entry_path = f"/cluster/novnc/{encoded_worker}/vnc.html"
    # 默认 compression=1 降低 VNC 服务端 zlib CPU；远端默认 quality=5 兼顾跨网流畅度。
    quality = _bounded_novnc_level(payload.get("quality"), 6 if is_local else 5)
    compression = _bounded_novnc_level(payload.get("compression"), 1)
    query = urlencode(
        {
            "autoconnect": "true",
            "resize": "scale",
            "quality": quality,
            "compression": compression,
            "path": socket_path,
            "access_token": access_token,
        }
    )
    return {
        "success": True,
        "worker_id": worker_id,
        "expires_at": expires_at,
        "url": f"{entry_path}?{query}",
    }

@router.get("/api/desktop/clipboard")
async def get_desktop_clipboard(
    worker_id: str = "",
    include_primary: bool = False,
    sync_terminal_primary: bool = False,
    _admin: CurrentUser = Depends(require_elevated_admin),
):
    """读取主机桌面 X11/Wayland UTF-8 剪贴板，绕过旧版 x0vncserver 无剪贴板或 x11vnc 仅 Latin-1 限制。"""
    try:
        resolved_worker = _novnc_worker_scope(worker_id, validate_remote=True)
        host, password, _ = _authorized_vnc_target(resolved_worker)
    except _NovncWorkerUnavailableError as exc:
        raise ApiError("DEPENDENCY_UNAVAILABLE", str(exc)) from exc
    except ValueError as exc:
        return error_response(str(exc), status_code=409)
    result = await run_in_bulkhead(
        "vnc",
        read_host_clipboard,
        vnc_manager.ssh_manager,
        host,
        password,
        include_primary=include_primary,
        sync_terminal_primary=sync_terminal_primary,
        limit=6,
    )
    if result.get("success"):
        result["worker_id"] = resolved_worker
    return _vnc_action_response(result)


@router.post("/api/desktop/clipboard")
async def set_desktop_clipboard(
    req: DesktopClipboardRequest,
    _admin: CurrentUser = Depends(require_elevated_admin),
):
    """将 UTF-8 文本写入主机桌面 X11/Wayland 剪贴板。"""
    try:
        resolved_worker = _novnc_worker_scope(str(req.worker_id or ""), validate_remote=True)
        host, password, _ = _authorized_vnc_target(resolved_worker)
    except _NovncWorkerUnavailableError as exc:
        raise ApiError("DEPENDENCY_UNAVAILABLE", str(exc)) from exc
    except ValueError as exc:
        return error_response(str(exc), status_code=409)
    result = await run_in_bulkhead(
        "vnc",
        write_host_clipboard,
        vnc_manager.ssh_manager,
        host,
        password,
        req.text,
        limit=6,
    )
    if result.get("success"):
        result["worker_id"] = resolved_worker
    return _vnc_action_response(result)


@router.get("/api/desktop/vnc/status")
async def get_desktop_vnc_status(
    _admin: CurrentUser = Depends(require_elevated_admin),
):
    """获取VNC状态"""
    cached = _vnc_status_cache.get("status")
    if cached is not None:
        return success_response(cached)
    try:
        result = await run_in_bulkhead("vnc", vnc_manager.get_vnc_status, limit=6)
        _vnc_status_cache.set("status", result)
        return success_response(result)
    except Exception:
        message = record_internal_error(
            logger, "获取 VNC 状态", "Error getting VNC status"
        )
        return ApiError.internal(message).to_response()


@router.post("/api/desktop/vnc/start")
async def start_desktop_vnc(
    req: VNCStartRequest | None = Body(default=None),
    _admin: CurrentUser = Depends(require_elevated_admin),
):
    """启动Ubuntu主机桌面VNC（Ubuntu桌面的VNC服务）"""

    cluster = cluster_port.get_cluster_service()
    requested_worker = str(req.worker_id if req else "").strip() or cluster.config.local_worker_id
    if requested_worker != cluster.config.local_worker_id:
        return error_response(
            "远端桌面只能通过 Worker Agent 的 restart-vnc 命令管理",
            status_code=409,
        )
    try:
        host, password, vnc_password = _authorized_vnc_target(requested_worker)
    except ValueError as exc:
        return error_response(str(exc), status_code=409)
    force_restart = bool(req and req.force_restart)

    # VNC 启动包含阻塞式 SSH 调用，放独立舱壁线程池避免占满默认 40 线程池。
    result = await run_in_bulkhead(
        "vnc", vnc_manager.start_vnc, host, password, vnc_password,
        limit=6, force_restart=force_restart,
    )
    _invalidate_vnc_status_cache()
    return _vnc_action_response(result)


@router.post("/api/desktop/vnc/stop")
async def stop_desktop_vnc(
    _admin: CurrentUser = Depends(require_elevated_admin),
):
    """停止Ubuntu主机桌面VNC"""
    result = await run_in_bulkhead("vnc", vnc_manager.stop_vnc, limit=6)
    _invalidate_vnc_status_cache()
    return _vnc_action_response(result)


# ==================== noVNC WebSocket Proxy ====================

@router.websocket("/websockify")
@router.websocket("/novnc/websockify")
@router.websocket("/novnc/novnc/websockify")
async def novnc_websockify_proxy(websocket: WebSocket):
    """Proxy noVNC websocket through the 5001 origin for Tailscale/remote access."""
    user, close_code = await asyncio.to_thread(validate_websocket_request, websocket)
    if close_code:
        await websocket.close(code=close_code)
        return
    worker_id = _novnc_worker_scope()
    if not _valid_novnc_access(websocket, user, worker_id):
        await websocket.close(code=4403)
        return
    websocket.state.requires_live_elevation = True
    subprotocol = _requested_novnc_subprotocol(websocket)
    upstream_url = f"{NOVNC_UPSTREAM_WS}/websockify"

    try:
        with websocket_registry.acquire_route_slot("novnc", limit=VNC_MAX_CONNECTIONS):
            await websocket.accept(subprotocol=subprotocol)
            if _local_direct_rfb_enabled():
                await _bridge_local_rfb_tcp(websocket, "127.0.0.1", VNC_PORT)
                return
            protocols = (subprotocol,) if subprotocol else ()
            async with (
                novnc_client_session(websocket) as session,
                session.ws_connect(
                    upstream_url,
                    protocols=protocols,
                    compress=0,
                    max_msg_size=0,
                ) as upstream,
            ):
                _enable_aiohttp_ws_nodelay(upstream)
                await _relay_novnc_websockets(websocket, upstream)
    except WebSocketLimitExceededError as exc:
        logger.warning("[noVNC] Connection quota exceeded: %s", exc)
        await websocket.close(code=4429, reason="Too many active noVNC connections")
    except Exception as e:
        logger.error(f"[noVNC] WebSocket proxy error: {e}")
        try:
            await websocket.close(code=1011)
        except Exception:
            pass


@router.websocket("/cluster/novnc/{worker_id}/websockify")
async def cluster_novnc_websockify_proxy(websocket: WebSocket, worker_id: str):
    """Proxy a Worker's noVNC socket through the Controller HTTPS origin."""
    user, close_code = await asyncio.to_thread(validate_websocket_request, websocket)
    if close_code:
        await websocket.close(code=close_code)
        return
    try:
        worker_id = _novnc_worker_scope(worker_id, validate_remote=False)
        upstream_http = _cluster_novnc_upstream(worker_id)
    except ValueError:
        await websocket.close(code=4404)
        return
    if not _valid_novnc_access(websocket, user, worker_id):
        await websocket.close(code=4403)
        return
    websocket.state.requires_live_elevation = True
    subprotocol = _requested_novnc_subprotocol(websocket)
    try:
        with websocket_registry.acquire_route_slot("novnc", limit=VNC_MAX_CONNECTIONS):
            await websocket.accept(subprotocol=subprotocol)
            from foundation.ports.cluster import worker_tokens

            worker_token = worker_tokens().get(worker_id, "")
            if not worker_token:
                raise RuntimeError("Worker noVNC token is not configured")
            upstream_url = (
                upstream_http.replace("http://", "ws://", 1)
                + "/websockify?token="
                + quote(worker_token, safe="")
            )
            protocols = (subprotocol,) if subprotocol else ()
            async with (
                novnc_client_session(websocket) as session,
                session.ws_connect(
                    upstream_url,
                    protocols=protocols,
                    compress=0,
                    max_msg_size=0,
                ) as upstream,
            ):
                _enable_aiohttp_ws_nodelay(upstream)
                await _relay_novnc_websockets(websocket, upstream)
    except WebSocketLimitExceededError as exc:
        logger.warning("[noVNC] Worker %s connection quota exceeded: %s", worker_id, exc)
        await websocket.close(code=4429, reason="Too many active noVNC connections")
    except Exception as exc:
        logger.error("[noVNC] Worker %s WebSocket proxy error: %s", worker_id, exc)
        try:
            await websocket.close(code=1011)
        except Exception:
            pass


# ==================== noVNC HTTP Proxy ====================

@router.get("/novnc")
@router.get("/novnc/{path:path}")
async def novnc_http_proxy(
    request: Request,
    path: str = "vnc.html",
    user: CurrentUser = Depends(require_authenticated_user),
):
    """Proxy noVNC static files through the 5001 origin."""
    worker_id = _novnc_worker_scope()
    if _novnc_entry_path(path) and not _valid_novnc_access(request, user, worker_id):
        raise ApiError.forbidden("noVNC access grant required")
    locale = novnc_locale_override(path)
    if locale is not None:
        return Response(content=locale, media_type="application/json", headers={"Cache-Control": "no-cache"})
    cache_control = (
        "no-cache"
        if path.endswith(('.html', '.json')) or path in {'', 'vnc.html'}
        else "public, max-age=86400"
    )
    try:
        local_asset = _read_local_novnc_asset(path)
        if local_asset is not None:
            body, media_type = local_asset
            return Response(
                content=body,
                status_code=200,
                media_type=media_type,
                headers={"Cache-Control": cache_control},
            )
    except _NovncProxyError as exc:
        return error_response(str(exc), status_code=502)
    upstream_url = build_novnc_upstream_url(path, request.scope.get("query_string", b""))
    try:
        async with (
            novnc_client_session(request) as session,
            session.get(
                upstream_url,
                allow_redirects=False,
                timeout=_NOVNC_HTTP_REQUEST_TIMEOUT,
            ) as upstream,
        ):
            body = await _read_novnc_body(upstream)
            body = novnc_asset_override(path, body)
            return Response(
                content=body,
                status_code=upstream.status,
                media_type=upstream.headers.get("content-type", "application/octet-stream"),
                headers={"Cache-Control": cache_control}
            )
    except _NovncProxyError as exc:
        return error_response(str(exc), status_code=502)
    except aiohttp.ClientConnectorError:
        return error_response("noVNC 服务未运行，请先启动 VNC", status_code=503)
    except Exception:
        message = record_internal_error(logger, "noVNC 代理转发", "[noVNC] HTTP proxy error")
        return error_response(f"noVNC 代理失败：{message}", status_code=502)


@router.get("/cluster/novnc/{worker_id}")
@router.get("/cluster/novnc/{worker_id}/{path:path}")
async def cluster_novnc_http_proxy(
    request: Request,
    worker_id: str,
    path: str = "vnc.html",
    user: CurrentUser = Depends(require_authenticated_user),
):
    """Serve Worker noVNC assets without mixed-content or browser routing issues."""
    try:
        worker_id = _novnc_worker_scope(worker_id, validate_remote=False)
        upstream = _cluster_novnc_upstream(worker_id)
    except _NovncWorkerUnavailableError as exc:
        raise ApiError.dependency_unavailable(str(exc)) from exc
    except ValueError as exc:
        return error_response(str(exc), status_code=409)
    if _novnc_entry_path(path) and not _valid_novnc_access(request, user, worker_id):
        raise ApiError.forbidden("noVNC access grant required")
    locale = novnc_locale_override(path)
    if locale is not None:
        return Response(content=locale, media_type="application/json", headers={"Cache-Control": "no-cache"})
    try:
        upstream_path = path.lstrip("/") or "vnc.html"
        url = f"{upstream}/{upstream_path}"
        upstream_query = _upstream_query_string(request.scope.get("query_string", b""))
        if upstream_query:
            url += "?" + upstream_query
        async with (
            novnc_client_session(request) as session,
            session.get(
                url,
                allow_redirects=False,
                timeout=_NOVNC_HTTP_REQUEST_TIMEOUT,
            ) as response,
        ):
            body = await _read_novnc_body(response)
            body = novnc_asset_override(upstream_path, body)
            cache = "no-cache" if upstream_path.endswith((".html", ".json")) else "public, max-age=86400"
            return Response(content=body, status_code=response.status,
                            media_type=response.headers.get("content-type", "application/octet-stream"),
                            headers={"Cache-Control": cache})
    except _NovncProxyError as exc:
        return error_response(str(exc), status_code=502)
    except ValueError as exc:
        return error_response(str(exc), status_code=409)
    except Exception:
        message = record_internal_error(
            logger, "Worker noVNC 代理转发", "[noVNC] worker HTTP proxy error"
        )
        return error_response(f"Worker noVNC 代理失败：{message}", status_code=502)


# ==================== Host Validation ====================

@router.post("/api/desktop/validate")
async def validate_desktop_host(
    req: dict = Body(...),
    _admin: CurrentUser = Depends(require_elevated_admin),
):
    """Reject browser-supplied targets; hosts must be registered as Workers."""
    return error_response(
        "不再接受客户端提交的主机或密码；请先将主机注册为受管 Worker",
        status_code=410,
    )
