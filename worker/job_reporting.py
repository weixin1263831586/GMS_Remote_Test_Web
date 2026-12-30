"""Tradefed job log streaming, fingerprint reporting, and result artifact upload mixin."""

from __future__ import annotations

import json
import logging
import os
import re
import shutil
import time
from pathlib import Path

from foundation.config.runtime_env import env_get
from foundation.tradefed.progress import parse_progress_line


logger = logging.getLogger("gms.worker")


class WorkerJobReportingMixin:
    """Mixin for WorkerAgent covering job log draining, fingerprints, and Tradefed result upload."""

    _JOB_EVENT_MAX_MESSAGE_CHARS = 4096

    def _flush_log_events(self, row, offsets: dict[str, int], sequence: int) -> int:
        events = []
        new_offsets = dict(offsets)
        row_keys = set(row.keys())
        batch_bytes = max(4096, int(env_get("GMS_WORKER_LOG_BATCH_CHARS", str(256 * 1024))))
        for log_name in ("stdout.log", "stderr.log"):
            path = Path(row["work_dir"]) / log_name
            if not path.exists():
                continue
            with path.open("rb") as handle:
                handle.seek(offsets[log_name])
                # 限制长时间测试的日志转发内存占用，按行边界切分避免截断半行或多字节 UTF-8。
                raw = handle.read(batch_bytes)
                if len(raw) == batch_bytes:
                    if b"\n" in raw:
                        raw = raw[:raw.rfind(b"\n") + 1]
                    else:
                        # 避免超长无换行单行在多字节 UTF-8 字符中间被硬切产生 U+FFFD
                        tail_start = len(raw) - 1
                        min_start = max(0, len(raw) - 4)
                        while tail_start > min_start and (raw[tail_start] & 0xC0) == 0x80:
                            tail_start -= 1
                        lead = raw[tail_start]
                        if lead >= 0xC0:
                            expected = 2 if lead < 0xE0 else (3 if lead < 0xF0 else 4)
                            if len(raw) - tail_start < expected and tail_start > 0:
                                raw = raw[:tail_start]
                new_offsets[log_name] = offsets[log_name] + len(raw)
            if not raw:
                continue
            text = raw.decode("utf-8", errors="replace")
            for line in text.splitlines():
                progress = parse_progress_line(line)
                chunks = [
                    line[i:i + self._JOB_EVENT_MAX_MESSAGE_CHARS]
                    for i in range(0, len(line), self._JOB_EVENT_MAX_MESSAGE_CHARS)
                ] or [""]
                for idx, chunk in enumerate(chunks):
                    events.append({"sequence": sequence, "event_type": "log",
                                   "source": log_name.removesuffix(".log"),
                                   "level": "error" if log_name == "stderr.log" else "info",
                                   "message": chunk, "payload": {
                                       "job_id": row["job_id"],
                                       "attempt_id": row["attempt_id"],
                                       "trace_id": row["trace_id"] if "trace_id" in row_keys else "",
                                       "operation_id": (
                                           row["operation_id"]
                                           if "operation_id" in row_keys else ""
                                       ),
                                       "worker_id": self.config.worker_id,
                                   }})
                    if progress and idx == 0:
                        events[-1]["event_type"] = "module_progress"
                        events[-1]["payload"]["progress"] = progress
                    sequence += 1
        if events:
            self.client.events(row["job_id"], row["attempt_id"], events)
            offsets.update(new_offsets)
        elif new_offsets != offsets:
            offsets.update(new_offsets)
        return sequence

    def _drain_log_events(
        self, row, offsets: dict[str, int], sequence: int,
        *, max_retries: int = 10, max_batches: int = 256,
    ) -> int:
        """进程退出后循环排干 stdout/stderr 直到 EOF，避免结尾 Summary 丢尾。"""
        failures = 0
        for _ in range(max_batches):
            before = dict(offsets)
            try:
                sequence = self._flush_log_events(row, offsets, sequence)
                failures = 0
            except Exception:
                failures += 1
                if failures >= max_retries:
                    logger.warning(
                        "post-exit log drain stopped after %d failures for %s",
                        failures, row["job_id"],
                    )
                    break
                time.sleep(1)
                continue
            if offsets == before:
                break
        else:
            logger.warning(
                "post-exit log drain reached max_batches=%d for %s; trailing logs may be truncated",
                max_batches, row["job_id"],
            )
        return sequence

    @staticmethod
    def _retry(action, attempts: int = 30, delay: float = 1.0):
        last_error = None
        for attempt in range(attempts):
            try:
                return action()
            except Exception as exc:
                last_error = exc
                if attempt + 1 >= attempts:
                    break
                time.sleep(delay)
        raise last_error or RuntimeError("operation failed")

    def _job_device_serials(self, row) -> list[str]:
        """从 jobs 表的 devices_json 解析设备序列号。"""
        try:
            keys = set(row.keys())
            raw = row["devices_json"] if "devices_json" in keys else "[]"
            devices = json.loads(raw or "[]")
        except Exception as exc:
            # 解析失败不能静默：指纹/失败取证会因此整体缺失，至少留 warning。
            logger.warning(
                "failed to parse devices_json for job %s: %s",
                row.get("job_id") if isinstance(row, dict) else row,
                exc,
            )
            devices = []
        serials = []
        for item in devices if isinstance(devices, list) else []:
            serial = str(item or "").strip()
            # 形如 "worker:serial" 的前缀去掉（与 _device_serials 约定一致）。
            if ":" in serial:
                serial = serial.split(":", 1)[1]
            if serial:
                serials.append(serial)
        return serials

    def _report_device_fingerprints(self, row) -> int:
        """任务开始时上报设备指纹事件，返回已占用的 sequence 数。

        事件表 UNIQUE(attempt_id, sequence)：多台设备若都从 0 开始会互相
        静默覆盖（INSERT OR IGNORE），还会吃掉第一条 stdout 日志，因此
        sequence 必须连续递增。
        """
        used = 0
        try:
            from .failure_evidence import collect_device_fingerprint

            for serial in self._job_device_serials(row):
                fingerprint = collect_device_fingerprint(serial)
                if not any(fingerprint.values()):
                    continue
                self._retry(lambda s=serial, f=fingerprint, seq=used: self.client.events(
                    row["job_id"], row["attempt_id"],
                    [{
                        "sequence": seq,
                        "event_type": "device_fingerprint",
                        "source": "worker",
                        "level": "info",
                        "message": f"device fingerprint for {s}",
                        "payload": {"serial": s, **f},
                    }],
                ))
                used += 1
        except Exception:
            logger.exception("device fingerprint report failed")
        return used

    _RESULT_DIR_RE = re.compile(r"RESULT DIRECTORY\s*:\s*(\S+)")
    _FINAL_LOG_RE = re.compile(r"process final logs:\s*(/\S+)")
    _RESULT_PATH_RE = re.compile(
        r"(/[^\s]+/results/\d{4}\.\d{2}\.\d{2}_\d{2}\.\d{2}\.\d{2}(?:\.\d+_\d+)?)"
    )

    def _find_tradefed_result_dir(self, stdout: str) -> Path | None:
        """Locate the Tradefed result directory from stdout.

        CTS/GTS print ``RESULT DIRECTORY:`` directly. VTS instead prints
        ``process final logs:`` pointing at a temp inv directory whose
        ``end_host_log_*.txt`` file contains the real results path.
        """
        # 1. CTS/GTS — direct RESULT DIRECTORY line
        for match in reversed(self._RESULT_DIR_RE.findall(stdout)):
            path = Path(match).expanduser().resolve()
            if path.is_dir():
                return path

        # 2. VTS — follow process final logs into the inv dir, then read the
        #    end_host_log file for the actual results/<timestamp> path.
        for match in reversed(self._FINAL_LOG_RE.findall(stdout)):
            final_path = Path(match).expanduser().resolve()
            result = self._result_dir_from_host_log(final_path)
            if result:
                return result
            inv_dir = final_path.parent if final_path.is_file() else final_path
            if inv_dir.is_dir():
                result = self._result_dir_from_inv_dir(inv_dir)
                if result:
                    return result
        return None

    def _result_dir_from_host_log(self, log_path: Path) -> Path | None:
        if not log_path.is_file():
            return None
        try:
            text = log_path.read_text(encoding="utf-8", errors="replace")
        except OSError:
            return None
        for match in self._RESULT_PATH_RE.finditer(text):
            candidate = Path(match.group(1)).resolve()
            if candidate.is_dir():
                return candidate
        return None

    def _result_dir_from_inv_dir(self, inv_dir: Path) -> Path | None:
        try:
            entries = list(inv_dir.iterdir())
        except OSError:
            return None
        for entry in entries:
            if entry.name.startswith("end_host_log_") and entry.suffix == ".txt":
                result = self._result_dir_from_host_log(entry)
                if result:
                    return result
        return None

    def _upload_tradefed_results(self, row, work_dir: Path) -> None:
        stdout_path = work_dir / "stdout.log"
        if not stdout_path.is_file():
            return
        with stdout_path.open("rb") as handle:
            handle.seek(0, os.SEEK_END)
            size = handle.tell()
            handle.seek(max(0, size - 4 * 1024 * 1024))
            stdout = handle.read().decode("utf-8", errors="replace")
        result_dir = self._find_tradefed_result_dir(stdout)
        if result_dir is None:
            # row 可能是 sqlite3.Row（无 .get）；用下标访问并容忍缺列。
            # sqlite3.Row 的 __contains__ 匹配列值而非列名，必须用 .keys()。
            logger.info(
                "no tradefed result directory found in stdout for job %s",
                row["job_id"] if "job_id" in row.keys() else "<unknown>",  # noqa: SIM118
            )
            return
        if not any(
            root.exists() and result_dir.is_relative_to(root.resolve())
            for root in self.config.suite_roots
        ):
            logger.warning("ignored result directory outside suite roots: %s", result_dir)
            return
        # VTS does not print "RESULT DIRECTORY:" in stdout; append it so the
        # controller can resolve the report name from the uploaded stdout.log.
        if "RESULT DIRECTORY" not in stdout:
            with stdout_path.open("a", encoding="utf-8") as handle:
                handle.write(f"\nRESULT DIRECTORY: {result_dir}\n")
            self._retry(lambda: self.client.upload_artifact(
                row["job_id"], row["attempt_id"], stdout_path, "log"))
        for name in ("test_result.xml", "test_result.html", "test_result_failures.html"):
            path = result_dir / name
            if path.is_file():
                self._retry(lambda p=path: self.client.upload_artifact(
                    row["job_id"], row["attempt_id"], p, "report"))
        archive_base = work_dir / "tradefed-results"
        archive_path = Path(shutil.make_archive(str(archive_base), "zip", result_dir))
        self._retry(lambda: self.client.upload_artifact(
            row["job_id"], row["attempt_id"], archive_path, "report-archive"))
