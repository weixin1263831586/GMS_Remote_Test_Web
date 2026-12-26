"""Durable Controller archive for the closed, job-owned SSH build log bundle."""
from __future__ import annotations

import hashlib
import json
import os
import re
import shlex
import shutil
import tempfile
import time
from pathlib import Path, PurePosixPath

from features.build.executor import BuildExecutionError, SshTmuxBuildBackend
from foundation.observability.timestamps import utc_iso
from foundation.proc.sync import release_sync_lock, try_acquire_sync_lock
from foundation.storage.files import sha256_file


_SUFFIXES = ("log", "sh", "rc", "done")


def _sync_directory(path: Path) -> None:
    fd = os.open(path, os.O_RDONLY | os.O_DIRECTORY)
    try:
        os.fsync(fd)
    finally:
        os.close(fd)


class BuildLogArchive:
    def __init__(self, root: Path):
        self.root = root

    @staticmethod
    def owns_path(job: dict) -> bool:
        workspace = str(job.get("remote_workspace") or "")
        if not workspace.startswith("/"):
            return False
        expected = SshTmuxBuildBackend._launch_paths(job["id"], workspace)
        return (job.get("remote_log_path") == expected["log_path"]
                and job.get("remote_session") == expected["session"])

    def _directory(self, job: dict) -> Path:
        # Do not use a caller-supplied path component as a local filesystem name.
        key = hashlib.sha256(str(job["id"]).encode()).hexdigest()
        return self.root / key / f"attempt-{int(job.get('attempt_generation') or 0)}"

    @staticmethod
    def _source_paths(job: dict) -> dict[str, str]:
        path = PurePosixPath(job["remote_log_path"])
        return {suffix: str(path.with_suffix("." + suffix)) for suffix in _SUFFIXES}

    @staticmethod
    def _binding(server: dict) -> list:
        return [server.get("id"), server.get("host"), int(server.get("port") or 22),
                server.get("username")]

    def archive(self, backend, server: dict, job: dict) -> dict:
        if not self.owns_path(job):
            raise BuildExecutionError("Unrecognized build log path")
        binding = json.loads(job.get("remote_log_binding_json") or "null")
        if binding != self._binding(server):
            raise BuildExecutionError("Build server identity missing or changed")
        paths = self._source_paths(job)
        parent = shlex.quote(str(PurePosixPath(paths["log"]).parent))
        guards = [f'test "$(realpath -e -- {parent})" = {parent}']
        for path in paths.values():
            quoted = shlex.quote(path)
            guards.append(f'test ! -L {quoted} && test -f {quoted}')
        code, _out, _err = backend._run(server, " && ".join(guards), timeout=30)
        if code != 0:
            raise BuildExecutionError("Build log bundle is not closed or has unsafe paths")
        directory = self._directory(job)
        self._check_archive_directory(directory)
        directory.mkdir(parents=True, exist_ok=True, mode=0o700)
        self._check_archive_directory(directory)
        # Archive runs under the job's exclusive lock. Interrupted transfers
        # leave only unpublished temporary files, which can be recreated.
        for part in directory.glob(".build-archive-*.part"):
            if part.is_file() and not part.is_symlink():
                part.unlink()
        files = {}
        for suffix, path in paths.items():
            with backend.open_log(server=server, path=path, done_path=paths["done"]) as handle:
                if not handle.is_closed():
                    raise BuildExecutionError("Build log has no confirmed completion marker")
                before = handle.version
                if shutil.disk_usage(directory).free < before.size:
                    raise BuildExecutionError("Insufficient Controller disk space for build archive")
                digest = hashlib.sha256()
                size = 0
                temp = None
                try:
                    with tempfile.NamedTemporaryFile(
                        dir=directory, prefix=".build-archive-", suffix=".part", delete=False,
                    ) as output:
                        temp = Path(output.name)
                        while chunk := handle.stream.read(1024 * 1024):
                            size += len(chunk)
                            digest.update(chunk)
                            output.write(chunk)
                        output.flush()
                        os.fsync(output.fileno())
                    after = handle.revalidate()
                    if before != after or size != before.size or not handle.is_closed():
                        raise BuildExecutionError("Build log changed during archival")
                    if sha256_file(temp) != digest.hexdigest():
                        raise BuildExecutionError("Controller archive checksum mismatch")
                    if suffix == "log":
                        seal = json.loads(job.get("log_seal_json") or "{}")
                        if seal and (seal.get("sha256") != digest.hexdigest() or seal.get("size") != size):
                            raise BuildExecutionError("Build archive does not match sealed evidence")
                    os.replace(temp, directory / ("build." + suffix))
                    files[suffix] = {"sha256": digest.hexdigest(), "size": size}
                finally:
                    if temp is not None:
                        temp.unlink(missing_ok=True)
        _sync_directory(directory)
        _sync_directory(directory.parent)
        _sync_directory(self.root)
        _sync_directory(self.root.parent)
        receipt = {"state": "archived", "generation": int(job.get("attempt_generation") or 0),
                   "binding": self._binding(server), "files": files, "archived_at": utc_iso()}
        # Compare transferred bytes with the server's own SHA-256 before
        # publishing a local read source.
        self._verify_bundle(backend, server, job, receipt, remove=False)
        return receipt

    def sweep_storage(self, attempts: list[tuple[str, int]], lock_root: Path) -> dict[str, int]:
        """Remove only expired, unpublished parts; report orphan evidence without deleting it."""
        result = {"removed_parts": 0, "freed_bytes": 0, "orphan_bytes": 0,
                  "orphan_attempts": 0, "removed_empty_dirs": 0}
        if self.root.is_symlink() or not self.root.is_dir():
            return result
        known = {(hashlib.sha256(job_id.encode()).hexdigest(), f"attempt-{generation}")
                 for job_id, generation in attempts}
        cutoff = time.time() - 24 * 3600
        for job_dir in self.root.iterdir():
            if (not re.fullmatch(r"[a-f0-9]{64}", job_dir.name)
                    or job_dir.is_symlink() or not job_dir.is_dir()):
                continue
            lock = try_acquire_sync_lock(lock_root / job_dir.name)
            if lock is None:
                continue
            try:
                for directory in job_dir.iterdir():
                    if (not re.fullmatch(r"attempt-[0-9]+", directory.name)
                            or directory.is_symlink() or not directory.is_dir()):
                        continue
                    orphan = (job_dir.name, directory.name) not in known
                    retained = 0
                    for item in directory.iterdir():
                        if item.is_symlink() or not item.is_file():
                            continue
                        size = item.stat().st_size
                        temporary = (re.fullmatch(r"\.build-archive-[a-zA-Z0-9_-]+\.part", item.name)
                                     or re.fullmatch(r"tmp[a-z0-9_]{8}", item.name))
                        if temporary and item.stat().st_mtime < cutoff:
                            item.unlink()
                            result["removed_parts"] += 1
                            result["freed_bytes"] += size
                        elif orphan:
                            retained += size
                    if orphan and any(directory.iterdir()):
                        result["orphan_attempts"] += 1
                        result["orphan_bytes"] += retained
                    elif directory.stat().st_mtime < cutoff and not any(directory.iterdir()):
                        directory.rmdir()
                        result["removed_empty_dirs"] += 1
                if job_dir.stat().st_mtime < cutoff and not any(job_dir.iterdir()):
                    job_dir.rmdir()
                    result["removed_empty_dirs"] += 1
            finally:
                release_sync_lock(lock)
        return result

    def _check_archive_directory(self, directory: Path) -> None:
        # Reject replacement of a job or attempt directory by a symlink.
        if any(path.is_symlink() for path in (self.root, directory.parent, directory)):
            raise BuildExecutionError("Unsafe Controller build archive directory")

    def local_source(self, job: dict, receipt: dict) -> tuple[Path, Path]:
        if receipt.get("generation") != int(job.get("attempt_generation") or 0):
            raise BuildExecutionError("Build archive generation mismatch")
        directory = self._directory(job)
        self._check_archive_directory(directory)
        log, done = directory / "build.log", directory / "build.done"
        try:
            for suffix, path in (("log", log), ("done", done)):
                if (path.is_symlink() or not path.is_file()
                        or path.stat().st_size != receipt["files"][suffix]["size"]):
                    raise BuildExecutionError("Controller build archive missing or truncated")
            if sha256_file(done) != receipt["files"]["done"]["sha256"]:
                raise BuildExecutionError("Controller build completion marker checksum mismatch")
        except (OSError, KeyError, TypeError) as exc:
            raise BuildExecutionError("Invalid Controller build archive receipt or files") from exc
        return log, done

    def cleanup(self, backend, server: dict, job: dict, receipt: dict) -> None:
        self._verify_bundle(backend, server, job, receipt, remove=True)

    def _verify_bundle(self, backend, server: dict, job: dict, receipt: dict, *, remove: bool) -> None:
        if not self.owns_path(job) or receipt.get("binding") != self._binding(server):
            raise BuildExecutionError("Build archive cleanup source changed")
        self.local_source(job, receipt)
        directory = self._directory(job)
        paths = self._source_paths(job)
        # Verify every archived byte before deleting any remote file. The
        # remote account owns the workspace; refuse symlinked log directories.
        checks = []
        deletes = []
        parent = str(PurePosixPath(paths["log"]).parent)
        checks.append(f'test "$(realpath -e -- {shlex.quote(parent)})" = {shlex.quote(parent)}')
        for suffix in _SUFFIXES:
            local = directory / ("build." + suffix)
            expected = receipt["files"][suffix]
            if (local.is_symlink() or not local.is_file()
                    or local.stat().st_size != expected["size"]
                    or sha256_file(local) != expected["sha256"]):
                raise BuildExecutionError("Controller build archive checksum mismatch")
            path = shlex.quote(paths[suffix])
            digest = shlex.quote(expected["sha256"])
            missing = "true" if remove else "false"
            checks.append(
                f'test ! -L {path} && {{ if test -e {path}; then '
                f'test -f {path} && actual=$(sha256sum -- {path}) && '
                f'test "${{actual%% *}}" = {digest}; else {missing}; fi; }}'
            )
            deletes.append(f"rm -f -- {path}")
        # Completion marker goes last, allowing an idempotent partial cleanup.
        code, _out, _err = backend._run(
            server, " && ".join(checks + (deletes if remove else [])), timeout=300,
        )
        if code != 0:
            raise BuildExecutionError("Remote build archive verification or cleanup not confirmed")
