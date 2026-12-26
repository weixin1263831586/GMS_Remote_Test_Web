"""Content-addressed URLs for trusted local browser templates and stylesheets."""

from __future__ import annotations

import hashlib
import re
from pathlib import Path
from typing import Any

from foundation.storage.cache import TTLCache


_BUSINESS_ASSET_CACHE: TTLCache[Path, tuple[int, int, bytes, str, str]] = TTLCache(
    3600, max_entries=256,
)


# Feature routes own allowlists; rendering and serving share path resolution.
_BUSINESS_ASSET_DIRS = {
    "/automation/": "features/automation/ui",
    "/cluster/": "features/cluster/ui",
    "/devices-console/": "features/devices/ui",
    "/gerrit-dashboard/": "features/gerrit/ui",
    "/gms-update-center/": "features/gms/ui",
    "/gms-update-radar/": "features/gms/radar/ui",
    "/redmine-agent/assets/": "features/redmine/ui",
}
_ASSET_URL = (
    "(?:" + "|".join(re.escape(prefix) for prefix in ("/static/", *_BUSINESS_ASSET_DIRS))
    + r")[a-z0-9/._-]+\.[a-z0-9]+"
)
_TAG_ASSET_URL = re.compile(
    r'(<(?:script|link|img)\b[^>]*?\b(?:src|href)=")('
    + _ASSET_URL + r')(\?v=[a-z0-9._-]+)?(")'
)
# Inline <style> url(...) and stylesheet @import url(...) references.
_CSS_ASSET_URL = re.compile(
    r'(url\(\s*["\']?)(/static/[a-z0-9/._-]+\.[a-z0-9]+)(\?v=[a-z0-9._-]+)?(["\']?\s*\))'
)
_CSS_IMPORT = re.compile(
    r'@import\s+url\(\s*["\']?(/static/[a-z0-9/._-]+\.css)(?:\?[^"\')\s]*)?["\']?\s*\)'
)
_VERSION_TOKEN = re.compile(rb"\?v=[A-Za-z0-9._-]+")


def _business_asset_path(url: str, project_root: Path) -> Path:
    for prefix, directory in _BUSINESS_ASSET_DIRS.items():
        if not url.startswith(prefix):
            continue
        name = url.removeprefix(prefix)
        if not re.fullmatch(r"[a-z0-9_-]+(?:[.][a-z0-9_-]+)*[.](?:js|css)", name):
            break
        return project_root / directory / name
    raise FileNotFoundError("unknown business asset URL")


def is_business_asset_url(url: str) -> bool:
    """Recognize the existing UI route namespace, without treating APIs as assets."""
    try:
        _business_asset_path(url, Path())
    except FileNotFoundError:
        return False
    return True


def _etag_matches(if_none_match: str, etag: str) -> bool:
    if not if_none_match:
        return False
    target = etag.removeprefix("W/").strip()
    for token in if_none_match.split(","):
        cleaned = token.strip()
        if cleaned == "*" or cleaned.removeprefix("W/").strip() == target:
            return True
    return False


def _read_business_asset_cached(path: Path) -> tuple[bytes, str, str]:
    st = path.stat()
    cached = _BUSINESS_ASSET_CACHE.get(path)
    if cached is not None and cached[0] == st.st_mtime_ns and cached[1] == st.st_size:
        return cached[2], cached[3], cached[4]
    content = path.read_bytes()
    digest = hashlib.sha256(content).hexdigest()
    etag = f'"{digest}"'
    short_digest = digest[:12]
    _BUSINESS_ASSET_CACHE.set(path, (st.st_mtime_ns, st.st_size, content, etag, short_digest))
    return content, etag, short_digest


def business_asset_response(url: str, media_type: str, request: Any | None = None):
    """Serve an already allowlisted business asset with ETag / immutable caching."""
    from fastapi.responses import Response

    from foundation.web.error_model import ApiError

    try:
        path = _business_asset_path(url, Path(__file__).resolve().parents[2])
        content, etag, short_digest = _read_business_asset_cached(path)
    except OSError as exc:
        raise ApiError.not_found("UI asset not found") from exc

    query_v = ""
    if_none_match = ""
    if request is not None:
        query_params = getattr(request, "query_params", None)
        if query_params is not None:
            query_v = str(query_params.get("v") or "").strip()
        headers = getattr(request, "headers", None)
        if headers is not None:
            if_none_match = str(headers.get("if-none-match") or "").strip()

    cache_control = (
        "private, max-age=31536000, immutable"
        if query_v and query_v == short_digest
        else "private, no-cache"
    )
    response_headers = {
        "Cache-Control": cache_control,
        "ETag": etag,
        "X-Content-Type-Options": "nosniff",
    }
    if _etag_matches(if_none_match, etag):
        return Response(status_code=304, headers=response_headers)
    return Response(
        content,
        media_type=media_type,
        headers=response_headers,
    )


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
        self._closure_stats: dict[str, tuple[tuple[Path, int, int], ...]] = {}

    def _path(self, url: str) -> Path:
        if url.startswith("/static/"):
            return self.directory / url.removeprefix("/static/")
        return _business_asset_path(url, self.directory.parent.parent)

    def _closure_with_stats(self, url: str) -> tuple[list[bytes], tuple[tuple[Path, int, int], ...]]:
        """Own content first, then every first-party ``@import`` target in order."""
        ordered: list[bytes] = []
        stats: list[tuple[Path, int, int]] = []
        seen: set[Path] = set()
        pending = [self._path(url)]
        while pending:
            path = pending.pop(0)
            resolved = path.resolve()
            if resolved in seen:
                continue
            seen.add(resolved)
            st = resolved.stat()
            stats.append((resolved, st.st_mtime_ns, st.st_size))
            content = _VERSION_TOKEN.sub(b"", resolved.read_bytes())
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
        return ordered, tuple(stats)

    def _closure(self, url: str) -> list[bytes]:
        ordered, _ = self._closure_with_stats(url)
        return ordered

    def digest(self, url: str) -> str | None:
        """Content digest of one first-party asset, or ``None`` when it is missing."""
        if self.frozen and url in self._versions:
            return self._versions[url]
        try:
            ordered, stats = self._closure_with_stats(url)
        except OSError:
            return None  # 文件缺失时保持原样，不做失败即崩
        digest = hashlib.sha256(b"\0".join(ordered)).hexdigest()[:12]
        self._versions[url] = digest
        self._closure_stats[url] = stats
        return digest

    def _stats_unchanged(self, url: str) -> bool:
        snapshot = self._closure_stats.get(url)
        if not snapshot:
            return False
        try:
            for resolved, mtime_ns, size in snapshot:
                st = resolved.stat()
                if st.st_mtime_ns != mtime_ns or st.st_size != size:
                    return False
        except OSError:
            return False
        return True

    def is_current(self) -> bool:
        if self.frozen:
            return True
        for url, digest in list(self._versions.items()):
            if self._stats_unchanged(url):
                continue
            if self._peek(url) != digest:
                return False
        return True

    def _peek(self, url: str) -> str | None:
        try:
            return hashlib.sha256(b"\0".join(self._closure(url))).hexdigest()[:12]
        except OSError:
            return None

    def rewrite(self, source: str, *, generation: str = ""):
        def substitute(match):
            url = match.group(2)
            digest = self.digest(url)
            if digest is None:
                return match.group(0)
            # Feature scripts are served by their own routes, not StaticFiles.
            # Bind parser-loaded business assets to the same deployment fence
            # as API requests and dynamic static imports.
            suffix = f"&amp;gms_generation={generation}" if generation and is_business_asset_url(url) else ""
            return f"{match.group(1)}{url}?v={digest}{suffix}{match.group(4)}"

        source = _TAG_ASSET_URL.sub(substitute, source)
        return _CSS_ASSET_URL.sub(substitute, source)


def version_browser_assets(
    source: str, *, versioner: StaticAssetVersioner | None = None, generation: str = "",
) -> str:
    """Version local assets using the application-owned registry when available."""
    if versioner is None:
        versioner = StaticAssetVersioner(Path(__file__).resolve().parents[2] / "web" / "static")
    return versioner.rewrite(source, generation=generation)



def browser_deployment_generation(project_root: Path) -> str:
    """Derive a stable generation from shipped frontend inputs at app creation.

    A restart with identical frontend bytes retains its generation. Runtime
    favicon downloads and user data are deliberately not deployment inputs.
    Production must deploy the shipped tree atomically, before restarting.
    """
    digest = hashlib.sha256()
    roots = ("web/shell", "web/templates", "web/static/js", "web/static/css",
             "web/static/vendor", *dict.fromkeys(_BUSINESS_ASSET_DIRS.values()))
    for directory in roots:
        root = project_root / directory
        for path in sorted(root.rglob("*")):
            if not path.is_file():
                continue
            name = path.relative_to(project_root).as_posix().encode()
            digest.update(len(name).to_bytes(8, "big"))
            digest.update(name)
            digest.update(hashlib.sha256(path.read_bytes()).digest())
    return digest.hexdigest()
