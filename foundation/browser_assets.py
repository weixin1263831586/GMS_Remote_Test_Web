"""Content-addressed URLs for trusted local browser templates and stylesheets."""

from __future__ import annotations

import hashlib
import re
from pathlib import Path


_TAG_ASSET_URL = re.compile(
    r'(<(?:script|link|img)\b[^>]*?\b(?:src|href)=")(/static/[a-z0-9/._-]+\.[a-z0-9]+)(\?v=[a-z0-9._-]+)?(")'
)
# Inline <style> url(...) and stylesheet @import url(...) references.
_CSS_ASSET_URL = re.compile(
    r'(url\(\s*["\']?)(/static/[a-z0-9/._-]+\.[a-z0-9]+)(\?v=[a-z0-9._-]+)?(["\']?\s*\))'
)
_CSS_IMPORT = re.compile(
    r'@import\s+url\(\s*["\']?(/static/[a-z0-9/._-]+\.css)(?:\?[^"\')\s]*)?["\']?\s*\)'
)
_VERSION_TOKEN = re.compile(rb"\?v=[A-Za-z0-9._-]+")


class StaticAssetVersioner:
    """Rewrite static asset URLs with content digests.

    ``head.html`` 曾维护约 60 个手工 ``?v=<日期标签>``：任何一处忘记 bump，
    浏览器就会继续使用旧缓存（本仓库真实踩坑：tools 网格改造时样式/脚本
    反复不生效）。版本号改为内容摘要后，任何文件变动都会改变 URL；生产
    模式在启动时计算一次，开发模式通过 ``is_current`` 纳入模板刷新判定。

    A stylesheet digest covers the sheet's first-party ``@import`` closure: a
    bundle URL changes whenever any of its chunks changes, so a cached bundle
    can never pin stale rules. Tokens written inside file contents are ignored
    by the digest, so re-versioning never invalidates itself.
    """

    def __init__(self, static_directory: Path, *, frozen: bool = False):
        self.directory = static_directory
        self.frozen = frozen
        self._versions: dict[str, str] = {}

    def _path(self, url: str) -> Path:
        return self.directory / url.removeprefix("/static/")

    def _closure(self, url: str) -> list[bytes]:
        """Own content first, then every first-party ``@import`` target in order."""
        ordered: list[bytes] = []
        seen: set[Path] = set()
        pending = [self._path(url)]
        while pending:
            path = pending.pop(0)
            resolved = path.resolve()
            if resolved in seen:
                continue
            seen.add(resolved)
            content = _VERSION_TOKEN.sub(b"", path.read_bytes())
            ordered.append(content)
            if path.suffix == ".css":
                css = content.decode("utf-8-sig", errors="replace")
                imports = _CSS_IMPORT.findall(css)
                for imported in imports:
                    pending.append(self._path(imported))
                # Non-import url() dependencies participate when present.
                # Missing optional images must not disable the stylesheet.
                for match in _CSS_ASSET_URL.finditer(css):
                    target = self._path(match.group(2))
                    if match.group(2) not in imports and target.is_file():
                        pending.append(target)
        return ordered

    def digest(self, url: str) -> str | None:
        """Content digest of one first-party asset, or ``None`` when it is missing."""
        if self.frozen and url in self._versions:
            return self._versions[url]
        try:
            ordered = self._closure(url)
        except OSError:
            return None  # 文件缺失时保持原样，不做失败即崩
        # 直接以内容哈希为缓存值：mtime/size 短路存在同长度快速改写的粒度盲区。
        digest = hashlib.sha256(b"\0".join(ordered)).hexdigest()[:12]
        self._versions[url] = digest
        return digest

    def is_current(self) -> bool:
        return self.frozen or all(self._peek(url) == digest for url, digest in list(self._versions.items()))

    def _peek(self, url: str) -> str | None:
        try:
            return hashlib.sha256(b"\0".join(self._closure(url))).hexdigest()[:12]
        except OSError:
            return None

    def rewrite(self, source: str):
        def substitute(match):
            url = match.group(2)
            digest = self.digest(url)
            if digest is None:
                return match.group(0)
            return f"{match.group(1)}{url}?v={digest}{match.group(4)}"

        source = _TAG_ASSET_URL.sub(substitute, source)
        return _CSS_ASSET_URL.sub(substitute, source)


def version_browser_assets(source: str, *, versioner: StaticAssetVersioner | None = None) -> str:
    """Version local assets using the application-owned registry when available."""
    if versioner is None:
        versioner = StaticAssetVersioner(Path(__file__).resolve().parents[1] / "web" / "static")
    return versioner.rewrite(source)
