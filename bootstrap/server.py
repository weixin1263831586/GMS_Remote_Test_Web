"""Uvicorn CLI with the Controller's HTTPS shutdown and low-latency WS defaults."""

from __future__ import annotations

import logging
import sys

from uvicorn.config import HTTP_PROTOCOLS, WS_PROTOCOLS
from uvicorn.main import main as uvicorn_main


logger = logging.getLogger(__name__)


def _register_default_protocols() -> None:
    """Register custom auto protocols with Uvicorn 0.50+ (websockets-sansio) guard."""
    if isinstance(HTTP_PROTOCOLS, dict) and "auto" in HTTP_PROTOCOLS:
        HTTP_PROTOCOLS["auto"] = "bootstrap.http_protocol:ShutdownHttpProtocol"
    else:
        logger.warning("Uvicorn HTTP_PROTOCOLS['auto'] unavailable; keeping upstream default")
    if isinstance(WS_PROTOCOLS, dict) and "auto" in WS_PROTOCOLS:
        # Preserve compatibility when Uvicorn transitions default auto WS backend
        # (e.g. websockets-sansio in 0.50+) without crashing at import time.
        WS_PROTOCOLS["auto"] = "bootstrap.ws_protocol:LowLatencyWebSocketProtocol"
    else:
        logger.warning("Uvicorn WS_PROTOCOLS['auto'] unavailable; keeping upstream default")


# 同时覆盖 multiprocessing 子进程导入本入口模块的场景。
_register_default_protocols()

# VNC Tight/JPEG/Zlib 像素流已是高熵压缩数据；默认关闭 permessage-deflate
# 避免在单线程事件循环中做二次 zlib 压缩并阻塞帧转发。
DEFAULT_WS_PER_MESSAGE_DEFLATE = False


def _inject_default_ws_flags(argv: list[str]) -> list[str]:
    if any(
        arg == "--ws-per-message-deflate"
        or arg.startswith("--ws-per-message-deflate=")
        or arg == "--ws"
        or arg.startswith("--ws=")
        for arg in argv[1:]
    ):
        return argv
    flag_value = "true" if DEFAULT_WS_PER_MESSAGE_DEFLATE else "false"
    return [*argv, "--ws-per-message-deflate", flag_value]


def main():
    # 保留 Uvicorn 完整 CLI，仅替换 auto 协议选择与默认 WS 压缩策略；显式参数仍可覆盖。
    sys.argv = _inject_default_ws_flags(sys.argv)
    uvicorn_main()


if __name__ == "__main__":
    main()
