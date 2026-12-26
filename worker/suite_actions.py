"""Suite-facing worker actions: execution, export, and report import."""

from __future__ import annotations

import base64
import hashlib
import json
import mimetypes
import os
import re
import shutil
import stat
import subprocess
import tarfile
import time
import urllib.parse
import urllib.request
import uuid
import zipfile
from collections.abc import Callable
from pathlib import Path
from typing import Any

from foundation.config.runtime_env import env_get
from foundation.net.outbound import open_outbound, resolve_outbound_target
from foundation.net.transport_policy import ARTIFACT_TRANSFER
from foundation.proc.processes import run_checked_command

from .config import WorkerConfig, _is_production


_SUITE_ARCHIVE_EXTENSIONS = (".zip", ".tar", ".tar.gz", ".tgz", ".tar.bz2")


def _suite_meta_path(archive: Path) -> Path:
    return archive.with_name(f".{archive.name}.sha256.meta.json")


def _read_verified_suite_sha256(archive: Path) -> str | None:
    """Return cached SHA-256 only when the archive stat fingerprint still matches."""
    meta_path = _suite_meta_path(archive)
    try:
        if meta_path.is_symlink() or not meta_path.is_file():
            return None
        st = archive.stat()
        meta = json.loads(meta_path.read_text(encoding="utf-8"))
        if (
            isinstance(meta, dict)
            and meta.get("size") == st.st_size
            and meta.get("mtime_ns") == st.st_mtime_ns
            and meta.get("ino") == st.st_ino
            and isinstance(meta.get("sha256"), str)
            and re.fullmatch(r"[a-f0-9]{64}", meta["sha256"])
        ):
            return meta["sha256"]
    except (OSError, ValueError, TypeError):
        return None
    return None


def _write_verified_suite_meta(archive: Path, digest: str) -> None:
    """Atomically persist the archive stat fingerprint and verified SHA-256."""
    meta_path = _suite_meta_path(archive)
    tmp_meta = archive.with_name(f".{archive.name}.{uuid.uuid4().hex}.meta.tmp")
    try:
        st = archive.stat()
        payload = {
            "sha256": digest,
            "size": st.st_size,
            "mtime_ns": st.st_mtime_ns,
            "ino": st.st_ino,
            "verified_at": int(time.time()),
        }
        tmp_meta.write_text(json.dumps(payload), encoding="utf-8")
        tmp_meta.replace(meta_path)
    except OSError:
        try:
            tmp_meta.unlink(missing_ok=True)
        except OSError:
            pass


def _evict_suite_cache_lru(target_root: Path, *, keep_path: Path) -> None:
    """Enforce optional GMS_WORKER_SUITE_CACHE_MAX_BYTES via oldest-mtime LRU eviction."""
    try:
        max_cache_bytes = int(env_get("GMS_WORKER_SUITE_CACHE_MAX_BYTES", "0"))
    except (TypeError, ValueError):
        return
    if max_cache_bytes <= 0:
        return
    candidates: list[tuple[int, int, Path]] = []
    total_bytes = 0
    for path in target_root.iterdir():
        if path.is_symlink() or not path.is_file():
            continue
        if not path.name.lower().endswith(_SUITE_ARCHIVE_EXTENSIONS):
            continue
        try:
            st = path.stat()
        except OSError:
            continue
        total_bytes += st.st_size
        if path.resolve() != keep_path.resolve():
            candidates.append((st.st_mtime_ns, st.st_size, path))
    if total_bytes <= max_cache_bytes:
        return
    candidates.sort(key=lambda item: item[0])
    for _, size, victim in candidates:
        if total_bytes <= max_cache_bytes:
            break
        try:
            victim.unlink(missing_ok=True)
            _suite_meta_path(victim).unlink(missing_ok=True)
            total_bytes -= size
        except OSError:
            continue


def execute_suite_action(config: WorkerConfig, payload: dict[str, Any],
                         progress_callback: Callable[[dict[str, Any]], None] | None = None) -> dict[str, Any]:
    action = payload.get("action")
    roots = [root.expanduser().resolve() for root in config.suite_roots if root.expanduser().exists()]
    if action == "list_archives":
        archives = []
        extensions = (".zip", ".tar", ".tar.gz", ".tgz", ".tar.bz2")
        for root in roots:
            for path in root.iterdir():
                if path.is_file() and path.name.lower().endswith(extensions):
                    st = path.stat()
                    name = path.name
                    default = next((name[:-len(ext)] for ext in extensions if name.lower().endswith(ext)), path.stem)
                    archives.append({"name": name, "path": str(path), "size": st.st_size,
                                     "modified": int(st.st_mtime), "default_dir_name": default})
        return {"archives": sorted(archives, key=lambda item: item["modified"], reverse=True)}
    if action == "download_url":
        url = str(payload.get("url") or "").strip()
        parsed = urllib.parse.urlparse(url)
        if parsed.scheme not in {"http", "https"} or not parsed.netloc:
            raise ValueError("suite URL must use http or https")
        if (
            _is_production()
            and parsed.scheme != "https"
        ):
            raise ValueError("production suite downloads require HTTPS")
        filename = str(payload.get("filename") or Path(urllib.parse.unquote(parsed.path)).name)
        if (not filename or Path(filename).name != filename
                or any(ord(character) < 32 for character in filename)):
            raise ValueError("suite URL has an invalid filename")
        target_root = roots[0] if roots else None
        if target_root is None:
            raise ValueError("no configured suite root exists")
        destination = target_root / filename
        expected_sha256 = str(payload.get('sha256') or '').lower()
        if expected_sha256 and not re.fullmatch(r'[a-f0-9]{64}', expected_sha256):
            raise ValueError('Invalid suite SHA-256')
        if destination.is_symlink():
            raise ValueError('Suite cache destination must not be a symlink')
        if expected_sha256 and destination.is_file():
            # Fast-path: trust sidecar digest when (size, mtime_ns, ino) matches,
            # avoiding multi-GB full-file re-hashing on every cache hit.
            if _read_verified_suite_sha256(destination) == expected_sha256:
                try:
                    os.utime(destination, None)
                    _write_verified_suite_meta(destination, expected_sha256)
                except OSError:
                    pass
                return {'archive_path': str(destination), 'file_size': destination.stat().st_size,
                        'sha256': expected_sha256, 'cache_hit': True, 'message': f'cache hit: {filename}'}
            cached = hashlib.sha256()
            with destination.open('rb') as handle:
                for block in iter(lambda: handle.read(1024 * 1024), b''):
                    cached.update(block)
            if cached.hexdigest() == expected_sha256:
                _write_verified_suite_meta(destination, expected_sha256)
                return {'archive_path': str(destination), 'file_size': destination.stat().st_size,
                        'sha256': expected_sha256, 'cache_hit': True, 'message': f'cache hit: {filename}'}
        # uuid 后缀：并发下载同一文件名时互不覆盖对方的 .part 临时文件。
        temporary = target_root / f".{filename}.{uuid.uuid4().hex}.part"
        max_bytes = int(env_get("GMS_WORKER_SUITE_DOWNLOAD_MAX_BYTES", str(80 * 1024 ** 3)))
        downloaded = 0
        checksum = hashlib.sha256()
        last_reported = 0
        try:
            headers = {"User-Agent": "GMS-Worker/0.1"}
            ssl_context = None
            controller = urllib.parse.urlparse(config.controller_url)
            default_ports = {"http": 80, "https": 443}
            is_controller_download_path = parsed.path.startswith(
                "/api/cluster/suite-library-download/"
            )
            if is_controller_download_path:
                # Browser-visible aliases are not part of the Worker's trust
                # configuration. Route reserved callback paths through the
                # configured Controller origin before attaching credentials.
                controller_path = controller.path.rstrip("/") + parsed.path
                url = urllib.parse.urlunparse((
                    controller.scheme,
                    controller.netloc,
                    controller_path,
                    "",
                    parsed.query,
                    "",
                ))
                parsed = urllib.parse.urlparse(url)
            controller_port = controller.port or default_ports.get(controller.scheme)
            download_port = parsed.port or default_ports.get(parsed.scheme)
            # Worker 凭据只能发往配置的 Controller 同源下载端点。路径本身
            # 不是可信边界，第三方站点可以构造完全相同的 URL path。
            is_controller_callback = (
                parsed.scheme == controller.scheme
                and parsed.hostname == controller.hostname
                and download_port == controller_port
                and is_controller_download_path
            )
            controller_authorization = ""
            if parsed.scheme == "https":
                import ssl
                if is_controller_callback:
                    controller_authorization = f"Bearer {config.token}"
                    ssl_context = ssl.create_default_context(
                        cafile=config.controller_ca or None
                    )
            elif is_controller_callback:
                controller_authorization = f"Bearer {config.token}"
            allowed_hosts = {
                host.strip() for host in env_get("GMS_WORKER_DOWNLOAD_ALLOWED_HOSTS", "").split(",")
                if host.strip()
            }
            if is_controller_callback:
                allowed_hosts.add(controller.hostname or "")
            target = resolve_outbound_target(url, allowed_private_hosts=allowed_hosts)
            request = urllib.request.Request(url, headers=headers)
            if controller_authorization:
                # urllib copies ordinary request headers across redirects.
                # Mark the Worker bearer as unredirected so a Controller
                # callback cannot bounce it to a different origin.
                request.add_unredirected_header(
                    "Authorization", controller_authorization
                )
            with open_outbound(request, target, timeout=ARTIFACT_TRANSFER.timeout, context=ssl_context) as response, temporary.open("wb") as output:
                try:
                    expected_bytes = int((getattr(response, "headers", None) or {}).get("Content-Length") or 0)
                except (AttributeError, TypeError, ValueError):
                    expected_bytes = 0
                while True:
                    block = response.read(1024 * 1024)
                    if not block:
                        break
                    downloaded += len(block)
                    if downloaded > max_bytes:
                        raise ValueError("suite download exceeds configured size limit")
                    output.write(block)
                    checksum.update(block)
                    if progress_callback and downloaded - last_reported >= 16 * 1024 * 1024:
                        headers = getattr(response, "headers", {})
                        total = int(payload.get("size_bytes") or headers.get("Content-Length") or 0)
                        progress_callback({"downloaded_bytes": downloaded, "total_bytes": total})
                        last_reported = downloaded
                # 与 Content-Length 比对，避免把截断的压缩包当成功保存。
                if expected_bytes and downloaded != expected_bytes:
                    raise ValueError(
                        f"suite download incomplete: received {downloaded} of {expected_bytes} bytes"
                    )
            if expected_sha256 and checksum.hexdigest() != expected_sha256:
                raise ValueError('Suite SHA-256 mismatch; the previous cache entry was preserved')
            temporary.replace(destination)
            _write_verified_suite_meta(destination, checksum.hexdigest())
            _evict_suite_cache_lru(target_root, keep_path=destination)
        except Exception:
            temporary.unlink(missing_ok=True)
            raise
        return {"archive_path": str(destination), "file_size": downloaded, 'sha256': checksum.hexdigest(), 'cache_hit': False,
                "message": f"downloaded {filename}"}
    if action == "extract":
        archive = Path(str(payload.get("archive_path") or "")).expanduser().resolve()
        if not archive.is_file() or not any(archive.is_relative_to(root) for root in roots):
            raise ValueError("archive is outside configured suite roots")
        folder = str(payload.get("target_dir_name") or "")
        if not re.fullmatch(r"[A-Za-z0-9._+-]+", folder):
            raise ValueError("invalid extraction folder")
        root = next(root for root in roots if archive.is_relative_to(root))
        destination = (root / folder).resolve()
        if not destination.is_relative_to(root) or destination.exists():
            raise ValueError("extraction destination already exists or is invalid")
        max_members = int(env_get(
            "GMS_WORKER_SUITE_EXTRACT_MAX_MEMBERS", "200000"
        ))
        max_bytes = int(env_get(
            "GMS_WORKER_SUITE_EXTRACT_MAX_BYTES", str(200 * 1024 ** 3)
        ))
        temporary = root / f".{folder}.extract-{uuid.uuid4().hex}"
        try:
            if zipfile.is_zipfile(archive):
                with zipfile.ZipFile(archive) as bundle:
                    members = bundle.infolist()
                    if len(members) > max_members:
                        raise ValueError("archive contains too many members")
                    if sum(item.file_size for item in members) > max_bytes:
                        raise ValueError("archive expands beyond configured size limit")
                    if any(
                        not (temporary / item.filename).resolve().is_relative_to(temporary)
                        or stat.S_IFMT(item.external_attr >> 16) == stat.S_IFLNK
                        for item in members
                    ):
                        raise ValueError("archive contains an unsafe path or link")
                    bundle.extractall(temporary)  # nosec B202
                    for item in members:
                        mode = (item.external_attr >> 16) & 0o777
                        target = (temporary / item.filename).resolve()
                        if mode and target.exists():
                            target.chmod(mode)
            elif tarfile.is_tarfile(archive):
                with tarfile.open(archive) as bundle:
                    members = bundle.getmembers()
                    if len(members) > max_members:
                        raise ValueError("archive contains too many members")
                    if sum(item.size for item in members if item.isfile()) > max_bytes:
                        raise ValueError("archive expands beyond configured size limit")
                    if any(
                        not (temporary / item.name).resolve().is_relative_to(temporary)
                        or not (item.isfile() or item.isdir())
                        for item in members
                    ):
                        raise ValueError("archive contains an unsafe path or link")
                    bundle.extractall(temporary, members=members, filter="data")
            else:
                if archive.name.lower().endswith(".zip"):
                    raise ValueError(
                        f"suite archive {archive.name} is incomplete or corrupted "
                        "(missing ZIP end-of-central-directory record); "
                        "delete and re-download the archive"
                    )
                raise ValueError("unsupported suite archive format")
            temporary.replace(destination)
        except Exception:
            shutil.rmtree(temporary, ignore_errors=True)
            raise
        return {"extracted_path": str(destination), "message": f"extracted {archive.name}"}
    suite_path = Path(str(payload.get("suite_path") or "")).expanduser().resolve()
    suite_root = suite_path.parent if suite_path.name == "tools" else suite_path
    if not any(root.exists() and suite_root.is_relative_to(root.resolve())
               for root in config.suite_roots):
        raise ValueError("suite path is outside configured roots")
    if action == "report_summaries":
        from .report_summaries import native_report_summaries

        return native_report_summaries(
            suite_root, test_type=str(payload.get("test_type") or ""),
            limit=payload.get("limit", 100),
        )
    if action == "list_results":
        tools_dir = suite_path if suite_path.name == "tools" else suite_root / "tools"
        launchers = sorted(
            path for path in tools_dir.glob("*-tradefed")
            if path.is_file() and os.access(path, os.X_OK)
        )
        if not launchers:
            raise ValueError("no executable tradefed launcher found in suite tools")
        try:
            completed = run_checked_command(
                [str(launchers[0])],
                input_text="list results\nexit\n",
                timeout=90,
                cwd=tools_dir,
                env={**os.environ, "TERM": "dumb"},
            )
        except subprocess.TimeoutExpired as exc:
            parts = [exc.stdout or "", exc.stderr or ""]
            output = "\n".join(
                value.decode(errors="replace") if isinstance(value, bytes) else value
                for value in parts if value
            )
            if "Session" not in output:
                raise RuntimeError("tradefed list results timed out") from exc
            return {"raw_output": output, "exit_code": 0, "launcher": launchers[0].name}
        output = "\n".join(filter(None, [completed.stdout, completed.stderr]))
        if completed.code != 0 and "Session" not in output:
            raise RuntimeError(output[-4000:] or "tradefed list results failed")
        return {"raw_output": output, "exit_code": completed.code,
                "launcher": launchers[0].name}
    if action == "read_file":
        relative = Path(str(payload.get("path") or ""))
        target = (suite_root / relative).resolve()
        if not target.is_relative_to(suite_root) or not target.is_file():
            raise ValueError("invalid suite file")
        max_bytes = int(env_get("GMS_WORKER_SUITE_READ_MAX_BYTES", str(32 * 1024 ** 2)))
        if target.stat().st_size > max_bytes:
            raise ValueError("suite file exceeds inline transfer limit")
        return {"filename": target.name, "content_type": mimetypes.guess_type(target.name)[0]
                or "application/octet-stream",
                "content_base64": base64.b64encode(target.read_bytes()).decode("ascii")}
    if action == "list":
        relative = Path(str(payload.get("path") or ""))
        target = (suite_root / relative).resolve()
        if not target.is_relative_to(suite_root) or not target.is_dir():
            raise ValueError("invalid suite directory")
        items = []
        for entry in sorted(target.iterdir(), key=lambda item: (not item.is_dir(), item.name.lower())):
            try:
                st = entry.stat()
            except OSError:
                continue
            rel = str(entry.relative_to(suite_root))
            items.append({"name": entry.name, "path": rel,
                          "type": "directory" if entry.is_dir() else "file",
                          "size": 0 if entry.is_dir() else st.st_size,
                          "modified": int(st.st_mtime),
                          "is_apk": entry.suffix.lower() == ".apk",
                          "is_jar": entry.suffix.lower() == ".jar"})
        return {"suite_path": str(suite_path), "suite_root": str(suite_root),
                "path": "" if target == suite_root else str(target.relative_to(suite_root)),
                "items": items}
    if action == "search":
        query = str(payload.get("query") or "").lower()
        limit = max(1, min(200, int(payload.get("limit") or 30)))
        items = []
        for current, dirs, files in os.walk(suite_root):
            # 深度预算：套件根下超过 6 层的冷门查询不再无限下钻，
            # 防止单次 search 遍历整树阻塞心跳。
            if len(Path(current).relative_to(suite_root).parts) >= 6:
                dirs[:] = []
            dirs[:] = [name for name in dirs if not name.startswith(".")]
            for name in sorted(dirs) + sorted(files):
                if query not in name.lower():
                    continue
                entry = Path(current) / name
                try:
                    st = entry.stat()
                except OSError:
                    continue
                items.append({"name": name, "path": str(entry.relative_to(suite_root)),
                              "type": "directory" if entry.is_dir() else "file",
                              "size": 0 if entry.is_dir() else st.st_size,
                              "modified": int(st.st_mtime),
                              "is_apk": entry.suffix.lower() == ".apk",
                              "is_jar": entry.suffix.lower() == ".jar"})
                if len(items) >= limit:
                    return {"suite_path": str(suite_path), "suite_root": str(suite_root),
                            "query": payload.get("query", ""), "items": items, "count": len(items)}
        return {"suite_path": str(suite_path), "suite_root": str(suite_root),
                "query": payload.get("query", ""), "items": items, "count": len(items)}
    raise ValueError(f"unsupported suite action: {action}")


def prepare_suite_export(config: WorkerConfig, payload: dict[str, Any]) -> tuple[Path, bool]:
    suite_path = Path(str(payload.get("suite_path") or "")).expanduser().resolve()
    suite_root = suite_path.parent if suite_path.name == "tools" else suite_path
    roots = [root.expanduser().resolve() for root in config.suite_roots if root.expanduser().exists()]
    if not any(suite_root.is_relative_to(root) for root in roots):
        raise ValueError("suite path is outside configured roots")
    target = (suite_root / Path(str(payload.get("path") or ""))).resolve()
    if not target.is_relative_to(suite_root) or not target.exists():
        raise ValueError("invalid suite export path")
    directory = bool(payload.get("directory"))
    if directory != target.is_dir():
        raise ValueError("suite export type does not match target")
    if payload.get("report_member"):
        member = Path(str(payload.get("path") or ""))
        parts = member.parts
        if (directory or member.is_absolute() or len(parts) < 3
                or parts[0] not in {"results", "logs"}
                or not _REPORT_DIRECTORY_RE.fullmatch(parts[1])
                or ".." in parts):
            raise ValueError("invalid report member selection")
        report_root = suite_root.joinpath(*parts[:2])
        if (report_root.resolve() != report_root
                or not target.is_relative_to(report_root) or not target.is_file()):
            raise ValueError("invalid report member path")
    if not directory:
        return target, False
    export_root = config.data_root / "exports"
    export_root.mkdir(parents=True, exist_ok=True)
    # Controller 只铸造 transfer-<32hex>（repository.transfers.create_transfer）；
    # transfer_id 直接拼进本地归档路径，半可信 Controller 的 "../" 会被
    # 写到 export_root 之外，必须先按同一字符集校验（同 app.py report-copy）。
    transfer_id = str(payload.get("transfer_id") or "")
    if not re.fullmatch(r"transfer-[a-f0-9]{32}", transfer_id):
        raise ValueError("invalid suite export transfer")
    archive_base = export_root / f"{transfer_id}-{target.name}"
    archive = Path(shutil.make_archive(str(archive_base), "zip", target.parent, target.name))
    return archive, True


_REPORT_DIRECTORY_RE = re.compile(
    r"^\d{4}\.\d{2}\.\d{2}_\d{2}\.\d{2}\.\d{2}(?:\.\d+)?(?:_\d+)?$"
)


def import_suite_report(
    config: WorkerConfig,
    archive_path: Path,
    target_suite_path: str,
    report_name: str,
) -> dict[str, Any]:
    """Safely import one Tradefed result directory into a configured suite."""
    if not _REPORT_DIRECTORY_RE.fullmatch(report_name):
        raise ValueError("invalid Tradefed report directory name")

    suite_path = Path(target_suite_path).expanduser().resolve()
    suite_root = suite_path.parent if suite_path.name == "tools" else suite_path
    roots = [
        root.expanduser().resolve()
        for root in config.suite_roots
        if root.expanduser().exists()
    ]
    if not suite_root.is_dir() or not any(suite_root.is_relative_to(root) for root in roots):
        raise ValueError("target suite path is outside configured roots")

    archive = Path(archive_path).resolve()
    allowed_archive_root = (config.data_root / "report-copies").resolve()
    if not archive.is_file() or not archive.is_relative_to(allowed_archive_root):
        raise ValueError("report archive is outside Worker staging")
    if not zipfile.is_zipfile(archive):
        raise ValueError("report archive is not a ZIP file")

    results_dir = suite_root / "results"
    results_dir.mkdir(parents=True, exist_ok=True)
    destination = results_dir / report_name
    if destination.exists():
        raise ValueError(f"target report already exists: {report_name}")

    max_files = max(1, int(env_get("GMS_WORKER_REPORT_COPY_MAX_FILES", "200000")))
    max_bytes = max(
        1,
        int(env_get("GMS_WORKER_REPORT_COPY_MAX_BYTES", str(20 * 1024 ** 3))),
    )
    staging = results_dir / f".gms-report-copy-{uuid.uuid4().hex}"
    staging.mkdir(mode=0o700)
    extracted_bytes = 0
    extracted_files = 0
    seen_paths: set[str] = set()
    try:
        with zipfile.ZipFile(archive) as bundle:
            members = bundle.infolist()
            if not members or len(members) > max_files:
                raise ValueError("report archive contains an invalid number of entries")
            declared_bytes = sum(max(0, member.file_size) for member in members)
            if declared_bytes > max_bytes:
                raise ValueError("report archive exceeds Worker extraction limit")

            for member in members:
                normalized_name = member.filename.replace("\\", "/").rstrip("/")
                parts = [part for part in normalized_name.split("/") if part]
                if (
                    not parts
                    or parts[0] != report_name
                    or normalized_name.startswith("/")
                    or any(part in {".", ".."} for part in parts)
                ):
                    raise ValueError("report archive contains an unsafe path")
                relative_name = "/".join(parts)
                if relative_name in seen_paths:
                    raise ValueError("report archive contains duplicate paths")
                seen_paths.add(relative_name)

                unix_mode = (member.external_attr >> 16) & 0xFFFF
                file_type = stat.S_IFMT(unix_mode)
                if file_type not in {0, stat.S_IFREG, stat.S_IFDIR}:
                    raise ValueError("report archive contains an unsupported entry")

                target = (staging / relative_name).resolve()
                if not target.is_relative_to(staging.resolve()):
                    raise ValueError("report archive contains an unsafe path")
                if member.is_dir():
                    target.mkdir(parents=True, exist_ok=True)
                    continue

                target.parent.mkdir(parents=True, exist_ok=True)
                with bundle.open(member) as source, target.open("xb") as output:
                    while block := source.read(1024 * 1024):
                        extracted_bytes += len(block)
                        if extracted_bytes > max_bytes:
                            raise ValueError("report archive exceeds Worker extraction limit")
                        output.write(block)
                extracted_files += 1

        staged_report = staging / report_name
        if not staged_report.is_dir() or extracted_files == 0:
            raise ValueError("report archive does not contain a result directory")
        if destination.exists():
            raise ValueError(f"target report already exists: {report_name}")
        staged_report.rename(destination)
    finally:
        shutil.rmtree(staging, ignore_errors=True)

    return {
        "report_name": report_name,
        "destination": str(destination),
        "file_count": extracted_files,
        "size_bytes": extracted_bytes,
    }


TRAEFED_LAUNCHER_FAMILIES = {
    "cts-tradefed": "cts",
    "gts-tradefed": "gts",
    "vts-tradefed": "vts",
    "sts-tradefed": "sts",
}


# XTS 套件目录下的大体积非启动器子目录：results/logs/testcases/jdk 等
# 可能包含上万个子目录，启动注册期若下钻会把扫盘拖慢到数分钟，导致 Worker
# 注册超时、Controller 就绪探针返回 503。tradefed 启动器只位于 tools/ 路径。
_SUITE_SCAN_PRUNE_DIRS = frozenset({
    "results",
    "logs",
    "testcases",
    "jdk",
    "subplans",
    "lib",
    "non-tradefed_results",
    "invocations",
    "media",
    "__pycache__",
})


def _prune_suite_walk_dirs(dirs: list[str], depth: int) -> None:
    if depth >= 5:
        dirs[:] = []
        return
    dirs[:] = [
        d for d in dirs
        if not d.startswith(".") and d.lower() not in _SUITE_SCAN_PRUNE_DIRS
    ]


def tradefed_launcher_families(suite_roots: list[Path]) -> set[str]:
    """注册期如实探测 tradefed 启动器，避免无套件的 Worker 谎报能力。

    与 ``scan_suites`` 相同的目录约定与遍历深度上限（suite_roots 下
    ≤5 层），跳过 results/logs/testcases/jdk 等非启动器大目录，只看
    文件名集合、不读版本，保证注册期在毫秒级完成。未挂载套件盘的 Worker
    / 本地 bridge 因此上报 ``cts/gts/vts/sts=False``，Controller 不会再
    向其派发必败任务。
    """
    found: set[str] = set()
    for root in suite_roots:
        if not root.exists():
            continue
        for current, dirs, files in os.walk(root):
            depth = len(Path(current).relative_to(root).parts)
            _prune_suite_walk_dirs(dirs, depth)
            for filename in TRAEFED_LAUNCHER_FAMILIES.keys() & set(files):
                if os.access(Path(current) / filename, os.X_OK):
                    found.add(TRAEFED_LAUNCHER_FAMILIES[filename])
    return found


def scan_suites(config: WorkerConfig) -> list[dict[str, Any]]:
    return scan_suite_roots(config.suite_roots)


def scan_suite_roots(roots: list[Path]) -> list[dict[str, Any]]:
    """Shared suite inventory for Controller-local and remote Workers."""
    suites = []
    seen = set()
    names = {"cts-tradefed", "gts-tradefed", "vts-tradefed", "sts-tradefed",
             "cts-v-host-tradefed"}
    for root in roots:
        if not root.exists():
            continue
        for current, dirs, files in os.walk(root):
            depth = len(Path(current).relative_to(root).parts)
            _prune_suite_walk_dirs(dirs, depth)
            for filename in names.intersection(files):
                executable = Path(current) / filename
                tools_path = str(executable.parent)
                if tools_path in seen:
                    continue
                seen.add(tools_path)
                suite_type, version = suite_details(executable)
                suites.append({
                    "suite_type": suite_type, "suite_version": version,
                    "suite_key": f"{suite_type}:{version or executable.parent.parent.name}",
                    "tools_path": tools_path, "checksum": "", "size_bytes": 0,
                    "available": os.access(executable, os.X_OK),
                })
    return suites


def suite_details(path: Path) -> tuple[str, str]:
    """Return the suite family and release parsed from a Tradefed path."""
    lowered = str(path).lower()
    # cts-v-host-tradefed 是 CTS Verifier 的主机端启动器，归入 cts-v 家族
    # （与 Controller 端 test_execution.suites 的映射一致）。
    if "cts-v-host-tradefed" in path.name.lower() or "cts-verifier" in lowered:
        suite_type = "CTS_V"
    else:
        suite_type = next(
            (
                name
                for name in ("CTS", "GTS", "VTS", "STS")
                if f"{name.lower()}-tradefed" in path.name.lower()
                or f"android-{name.lower()}" in lowered
            ),
            "XTS",
        )
    match = re.search(
        r"(?:android-)?(?:cts|gts|vts|sts)[-_]?(?:verifier-)?([0-9]+(?:_r[0-9]+)?)",
        lowered,
    )
    return suite_type, match.group(1) if match else ""
