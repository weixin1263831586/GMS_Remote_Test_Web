"""Uvicorn CLI with the Controller's HTTPS shutdown and low-latency WS defaults."""

from __future__ import annotations

import sys

from uvicorn.config import HTTP_PROTOCOLS, WS_PROTOCOLS
from uvicorn.main import main as uvicorn_main


# 同时覆盖 multiprocessing 子进程导入本入口模块的场景。
HTTP_PROTOCOLS["auto"] = "bootstrap.http_protocol:ShutdownHttpProtocol"
WS_PROTOCOLS["auto"] = "bootstrap.ws_protocol:LowLatencyWebSocketProtocol"

# VNC Tight/JPEG/Zlib 像素流已是高熵压缩数据；默认关闭 permessage-deflate
# 避免在单线程事件循环中做二次 zlib 压缩并阻塞帧转发。
DEFAULT_WS_PER_MESSAGE_DEFLATE = False


def _inject_default_ws_flags(argv: list[str]) -> list[str]:
    if any(
        arg == "--ws-per-message-deflate"
        or arg.startswith("--ws-per-message-deflate=")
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
