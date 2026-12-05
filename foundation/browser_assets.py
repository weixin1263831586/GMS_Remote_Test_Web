"""Content-addressed URLs for trusted local browser templates."""

from __future__ import annotations

import hashlib
import re
from pathlib import Path


_STATIC_ASSET_URL = re.compile(
    r'((?:<script\b[^>]*?\bsrc=|<link\b[^>]*?\bhref=)")'
    r'(/static/[a-z0-9/._-]+\.(?:js|css))'
    r'(\?v=[a-z0-9._-]+)?(")'
)



class StaticAssetVersioner:
    """Rewrite static script/stylesheet URLs with content digests.

    head.html 曾维护约 60 个手工 ``?v=<日期标签>``：任何一处忘记 bump，
    浏览器就会继续使用旧缓存（本仓库真实踩坑：tools 网格改造时样式/脚本
    反复不生效）。版本号改为内容摘要后，任何文件变动都会改变 URL；生产
    模式在启动时计算一次，开发模式通过 ``is_current`` 纳入模板刷新判定。
    """

    def __init__(self, static_directory: Path):
        self.directory = static_directory
        self._versions: dict[str, str] = {}

    def _digest_for(self, url: str) -> str | None:
        path = self.directory / url.removeprefix("/static/")
        try:
            digest = hashlib.sha256(path.read_bytes()).hexdigest()[:12]
        except OSError:
            return None  # 文件缺失时保持原样，不做失败即崩
        # 直接以内容哈希为缓存值：mtime/size 短路存在同长度快速改写的粒度盲区。
        self._versions[url] = digest
        return digest

    def is_current(self) -> bool:
        try:
            for url, digest in self._versions.items():
                current = hashlib.sha256(
                    (self.directory / url.removeprefix("/static/")).read_bytes()
                ).hexdigest()[:12]
                if current != digest:
                    return False
        except OSError:
            return False
        return True

    def rewrite(self, source: str):
        def substitute(match):
            digest = self._digest_for(match.group(2))
            if digest is None:
                return match.group(0)
            return f'{match.group(1)}{match.group(2)}?v={digest}{match.group(4)}'

        return _STATIC_ASSET_URL.sub(substitute, source)



def version_browser_assets(source: str) -> str:
    """Version local assets in a standalone document, using the Shell policy."""
    return StaticAssetVersioner(Path(__file__).resolve().parents[1] / "web" / "static").rewrite(source)
