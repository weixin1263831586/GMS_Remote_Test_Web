"""Build report downloads from the suite's Tradefed results and logs."""

from __future__ import annotations

import asyncio
import contextlib
import logging
import os
import shutil
import tempfile
import zipfile
from contextlib import asynccontextmanager
from dataclasses import dataclass
from pathlib import Path, PurePosixPath
from typing import Any

from foundation.ports import cluster as cluster_port
from foundation.task_runtime.tasks import run_owned_thread
from foundation.web.error_model import ApiError

from .display import report_display_name, tradefed_result_folder_name


logger = logging.getLogger(__name__)


def _report_suite_root(report: dict[str, Any], result_dir: str) -> str | None:
    """Resolve the report's trusted suite root for untrusted-path containment.

    Prefers the recorded absolute ``suite_path`` (same ``tools``-stripping
    semantics as ``downloads.report_suite_location``); legacy records
    without one fall back to the trusted result_dir layout
    ``<suite_root>/results/<run_folder>``.
    """
    suite_path = str(report.get("suite_path") or "").strip()
    if suite_path:
        expanded = os.path.expanduser(suite_path)
        if os.path.isabs(expanded):
            root = os.path.realpath(expanded)
            if os.path.basename(root) == "tools":
                root = os.path.dirname(root)
            return root
    if not result_dir:
        return None
    return os.path.dirname(os.path.dirname(os.path.abspath(result_dir)))


def _contained_log_dir(
    report: dict[str, Any], result_dir: str, candidate: str
) -> str | None:
    """Confine an untrusted ``LOG DIRECTORY`` value to the report suite root.

    ``invocation_summary.txt`` 是设备/套件运行环境产出的不可信证据：其中
    声明的任意绝对路径不得被直接当作可读日志目录（收容做法与
    ``downloads.local_report_directories`` 一致）。越界（含 symlink 经
    realpath 解析后出根）一律忽略该目录。
    """
    if not candidate:
        return None
    root = _report_suite_root(report, result_dir)
    if not root:
        return None
    resolved = os.path.realpath(candidate)
    if resolved != root and not resolved.startswith(root + os.sep):
        logger.warning(
            "Ignoring LOG DIRECTORY outside report suite root: %s", candidate
        )
        return None
    return resolved


@dataclass(frozen=True)
class ReportBundle:
    path: Path
    file_count: int
    sources: tuple[str, ...]


def report_suite_location(report: dict[str, Any]) -> tuple[Path, str]:
    """Resolve the suite root and validated Tradefed run folder."""
    suite_path = Path(str(report.get("suite_path") or "")).expanduser()
    if not suite_path.is_absolute():
        raise FileNotFoundError("Report suite path is missing")
    suite_path = suite_path.resolve()
    suite_root = suite_path.parent if suite_path.name == "tools" else suite_path
    run_folder = tradefed_result_folder_name(
        report_display_name(report),
        report.get("source_timestamp"),
        report.get("timestamp"),
    )
    if not run_folder:
        raise FileNotFoundError("Report result folder is missing")
    return suite_root, run_folder


def local_report_directories(report: dict[str, Any]) -> dict[str, Path]:
    """Return existing local results/logs directories for a report."""
    suite_root, run_folder = report_suite_location(report)
    directories: dict[str, Path] = {}
    for kind in ("results", "logs"):
        target = (suite_root / kind / run_folder).resolve()
        if target.is_relative_to(suite_root) and target.is_dir():
            directories[kind] = target
    return directories


def _temporary_zip_path() -> Path:
    descriptor, raw_path = tempfile.mkstemp(
        prefix="gms-report-download-",
        suffix=".zip",
    )
    os.close(descriptor)
    return Path(raw_path)


def _safe_archive_member(name: str) -> PurePosixPath | None:
    member = PurePosixPath(str(name or ""))
    if not name or member.is_absolute() or ".." in member.parts:
        return None
    return member


def create_local_report_bundle(report: dict[str, Any]) -> ReportBundle | None:
    """Create a ZIP containing the real local results and logs trees."""
    directories = local_report_directories(report)
    if not directories:
        return None
    _suite_root, run_folder = report_suite_location(report)
    archive_path = _temporary_zip_path()
    count = 0
    try:
        with zipfile.ZipFile(
            archive_path,
            "w",
            compression=zipfile.ZIP_DEFLATED,
            allowZip64=True,
        ) as archive:
            for kind, source in directories.items():
                for current, dirnames, filenames in os.walk(source):
                    current_path = Path(current)
                    dirnames[:] = [
                        name for name in dirnames
                        if not (current_path / name).is_symlink()
                    ]
                    for filename in filenames:
                        path = current_path / filename
                        if path.is_symlink() or not path.is_file():
                            continue
                        relative = path.relative_to(source)
                        archive.write(
                            path,
                            (PurePosixPath(kind) / run_folder / PurePosixPath(relative.as_posix())).as_posix(),
                        )
                        count += 1
        if not count:
            archive_path.unlink(missing_ok=True)
            return None
        return ReportBundle(archive_path, count, tuple(directories))
    except Exception:
        archive_path.unlink(missing_ok=True)
        raise


def merge_remote_report_exports(
    exports: dict[str, Path],
) -> ReportBundle | None:
    """Merge trusted Worker directory exports beneath results/ and logs/."""
    if not exports:
        return None
    archive_path = _temporary_zip_path()
    count = 0
    try:
        with zipfile.ZipFile(
            archive_path,
            "w",
            compression=zipfile.ZIP_DEFLATED,
            allowZip64=True,
        ) as output:
            for kind, source_archive in exports.items():
                with zipfile.ZipFile(source_archive) as source:
                    for info in source.infolist():
                        member = _safe_archive_member(info.filename)
                        mode = (info.external_attr >> 16) & 0o170000
                        if info.is_dir() or member is None or mode == 0o120000:
                            continue
                        target_info = zipfile.ZipInfo(
                            (PurePosixPath(kind) / member).as_posix(),
                            date_time=info.date_time,
                        )
                        target_info.compress_type = zipfile.ZIP_DEFLATED
                        target_info.external_attr = info.external_attr
                        with source.open(info) as input_file, output.open(target_info, "w") as output_file:
                            shutil.copyfileobj(input_file, output_file, length=1024 * 1024)
                        count += 1
        if not count:
            archive_path.unlink(missing_ok=True)
            return None
        return ReportBundle(archive_path, count, tuple(exports))
    except Exception:
        archive_path.unlink(missing_ok=True)
        raise


async def create_remote_report_bundle(
    report: dict[str, Any],
    *,
    owner_id: str,
    actor_id: str,
    timeout_seconds: float = 300,
) -> ReportBundle | None:
    """Export results/logs through the existing authenticated Worker channel.

    The Worker command carries the acting principal, so a bundle export is
    attributable without deriving it from the report owner.
    """
    if not str(actor_id or "").strip():
        raise ValueError("Report bundle export requires an explicit acting principal")
    cluster = cluster_port.get_cluster_service()
    worker_id = str(report.get("worker_id") or "")
    if not worker_id or worker_id == cluster.config.local_worker_id:
        return None

    _suite_root, run_folder = report_suite_location(report)
    paths = [f"{kind}/{run_folder}" for kind in ("results", "logs")]
    archives = await cluster.fetch_suite_exports(
        worker_id, str(report.get("suite_path") or ""), paths,
        owner_id=owner_id, actor_id=actor_id, timeout_seconds=timeout_seconds,
        report_id=str(report.get("report_id") or ""),
    )
    exports = {name.split("/", 1)[0]: path for name, path in archives.items()}

    def merge_and_release_exports():
        try:
            return merge_remote_report_exports(exports)
        finally:
            for archive_path in exports.values():
                with contextlib.suppress(OSError):
                    archive_path.unlink(missing_ok=True)

    return await asyncio.to_thread(merge_and_release_exports)


def remove_report_bundle(path: Path | str) -> None:
    Path(path).unlink(missing_ok=True)


def _export_directory_members(archives: dict[str, Path], folder: str) -> dict[str, list[dict[str, Any]]]:
    files: dict[str, list[dict[str, Any]]] = {"logs": [], "results": []}
    for path, archive_path in archives.items():
        tree = path.split("/", 1)[0]
        seen: set[str] = set()
        with zipfile.ZipFile(archive_path) as archive:
            for info in archive.infolist():
                parts = _safe_archive_member(info.filename)
                if (info.is_dir() or parts is None or len(parts.parts) < 2
                        or parts.parts[0] != folder or "\\" in info.filename
                        or (info.external_attr >> 16) & 0o170000 == 0o120000):
                    continue
                relative = PurePosixPath(*parts.parts[1:]).as_posix()
                if relative in seen:
                    raise ApiError.conflict("Ambiguous report member")
                seen.add(relative)
                files[tree].append({
                    "name": parts.name, "relative_path": relative, "size": info.file_size,
                })
        files[tree].sort(key=lambda item: item["relative_path"])
    return files


@asynccontextmanager
async def worker_report_members(report, *, owner_id, actor_id, selected):
    """Read a single transferred member or the metadata of the exported roots."""
    if not owner_id or not actor_id or not report.get("report_id"):
        raise ApiError.not_found("Report not found")
    try:
        _, folder = report_suite_location(report)
    except FileNotFoundError as exc:
        raise ApiError.not_found("Report folder not found") from exc
    kind = "logs" if selected.startswith("logs/") else "results"
    member = selected.removeprefix("logs/")
    if selected and (not member or any(part in {"", ".", ".."} for part in member.split("/"))):
        raise ApiError.not_found("Report file not found")
    paths = [f"{kind}/{folder}/{member}"] if selected else [f"results/{folder}", f"logs/{folder}"]
    try:
        archives = await cluster_port.get_cluster_service().fetch_suite_exports(
            report["worker_id"], str(report.get("suite_path") or ""), paths,
            owner_id=owner_id, actor_id=actor_id, timeout_seconds=300,
            report_id=report["report_id"], directory=not selected,
        )
    except TimeoutError as exc:
        raise ApiError.dependency_timeout("Worker report export timed out") from exc
    except (RuntimeError, OSError, ValueError) as exc:
        raise ApiError.upstream_failure("Worker report export failed", service="worker") from exc
    try:
        if selected:
            source = archives.get(paths[0])
            if source is None:
                raise ApiError.not_found("Report file not found")
            yield source, {}, True
        else:
            try:
                files = await run_owned_thread(_export_directory_members, archives, folder)
            except (OSError, zipfile.BadZipFile, RuntimeError) as exc:
                raise ApiError.upstream_failure(
                    "Unreadable Worker report export", service="worker"
                ) from exc
            yield None, files, all(path in archives for path in paths)
    finally:
        def _cleanup_archives() -> None:
            for archive in archives.values():
                with contextlib.suppress(OSError):
                    Path(archive).unlink(missing_ok=True)

        if archives:
            try:
                await asyncio.shield(run_owned_thread(_cleanup_archives))
            except asyncio.CancelledError:
                _cleanup_archives()
                raise
