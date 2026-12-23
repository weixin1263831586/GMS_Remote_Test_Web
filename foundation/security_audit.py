"""
Security audit logging for web and CLI operations.
"""
import fcntl
import hashlib
import hmac
import json
import logging
import os
import queue
import re
import stat
import tempfile
import threading
import time
import urllib.parse
from collections.abc import Callable
from contextlib import contextmanager
from pathlib import Path
from typing import Any
from uuid import uuid4

from foundation.key_cache import cached_key, key_file_fingerprint
from foundation.redaction import redact_sensitive_data, redact_sensitive_text
from foundation.runtime_env import env_get
from foundation.runtime_settings import is_production_environment
from foundation.timestamps import utc_iso


# 权威敏感字段模式见 foundation/redaction.py；本清单按子串匹配语义
# 展开，新增字段先对齐 redaction 再来此处补齐。
SENSITIVE_KEYWORDS = (
    'password',
    'passwd',
    'pswd',
    'token',
    'secret',
    'api_key',
    'apikey',
    'api-key',
    'authorization',
    'cookie',
    'pair_code',
    'private_key',
    'private-key',
)

_WORD_BOUNDARY_PATTERN = re.compile(r'(?:' + '|'.join(re.escape(kw) for kw in SENSITIVE_KEYWORDS) + r')', re.IGNORECASE)

# Share the same rotation and permission checks as encrypted configuration.
_AUDIT_KEY_CACHE: dict[str, tuple[object, bytes]] = {}
_AUDIT_KEY_CACHE_LOCK = threading.Lock()


def _audit_key_fingerprint(path: Path) -> tuple[int, ...] | None:
    return key_file_fingerprint(path)


def _cached_audit_key(
    cache_key: str,
    fingerprint: Callable[[], object],
    load: Callable[[], bytes],
) -> bytes:
    return cached_key(_AUDIT_KEY_CACHE, _AUDIT_KEY_CACHE_LOCK, cache_key, fingerprint, load)


class SecurityAuditLogger:
    """Append-only, HMAC hash-chained JSONL audit log."""

    # 日志超过软上限后，在下次写入时裁剪并重建哈希链。
    MAX_LOG_BYTES = 50 * 1024 * 1024
    # When rotating, retain the most recent this-many bytes of the tail.
    ROTATE_KEEP_BYTES = 10 * 1024 * 1024

    def __init__(self, log_path: str | None = None, max_read_lines: int = 5000):
        # 审计日志固定存放在运行数据目录（settings.data_root，
        # 如 data/security_audit.json），不随模块位置推导路径。
        if log_path is None:
            from foundation.config import settings

            # Pytest deliberately skips deployment runtime settings. Keep its
            # audit traffic in a separate file so test requests can never
            # append records signed with a test key to the production chain.
            filename = (
                'security_audit.test.json'
                if env_get('GMS_SKIP_RUNTIME_ENV')
                else 'security_audit.json'
            )
            log_path = str(settings.data_root / filename)
        self.log_path = log_path
        self.lock_path = f'{log_path}.lock'
        self.max_read_lines = max_read_lines
        self._lock = threading.Lock()
        parent = os.path.dirname(self.log_path)
        if parent:
            os.makedirs(parent, exist_ok=True)
        if os.path.exists(self.log_path):
            os.chmod(self.log_path, 0o600)
        # Parsed-record cache keyed on the log file's mtime. The audit log is
        # append-only, so its mtime changes exactly when a record is added —
        # reading it inside the same lock as writes gives a cheap invalidation
        # signal. Without this, every page load re-read the whole file and
        # json.loads'd up to 5000 lines (the security-audit page was slow).
        self._cache_mtime: tuple[int, int] | None = None
        self._cache_records: list[dict[str, Any]] = []
        self._cache_stats: dict[str, int] = {'total': 0, 'web': 0, 'cli': 0, 'api': 0, 'page_view': 0, 'errors': 0}
        self._head_hash: str | None = None
        self._async_queue: queue.Queue[dict[str, Any] | None] = queue.Queue(maxsize=2048)
        self._async_lock = threading.Lock()
        self._async_cond = threading.Condition(self._async_lock)
        self._async_worker: threading.Thread | None = None
        self._async_pending = 0
        self._async_closing = False
        self._dropped_events = 0
        self._last_drop_warn_monotonic = 0.0

    def _ensure_async_worker_locked(self) -> bool:
        if self._async_closing:
            return False
        if self._async_worker is not None and self._async_worker.is_alive():
            return True
        worker = threading.Thread(
            target=self._async_writer_loop,
            name='gms-audit-writer',
            daemon=True,
        )
        self._async_worker = worker
        worker.start()
        return True

    def _ensure_async_worker(self) -> None:
        with self._async_lock:
            self._ensure_async_worker_locked()

    def _async_writer_loop(self) -> None:
        while True:
            item = self._async_queue.get()
            if item is None:
                self._async_queue.task_done()
                return
            try:
                self.log_event(item)
            except Exception:
                logging.getLogger(__name__).exception('Async security audit write failed')
            finally:
                self._async_queue.task_done()
                with self._async_cond:
                    if self._async_pending > 0:
                        self._async_pending -= 1
                    if self._async_pending == 0:
                        self._async_cond.notify_all()

    def enqueue_event(self, event: dict[str, Any]) -> bool:
        """Queue an audit event for off-critical-path durable write."""
        payload = dict(event)
        with self._async_lock:
            if not self._ensure_async_worker_locked():
                sync_fallback = True
            else:
                sync_fallback = False
                try:
                    self._async_queue.put_nowait(payload)
                    self._async_pending += 1
                    return True
                except queue.Full:
                    now = time.monotonic()
                    self._dropped_events += 1
                    dropped = self._dropped_events
                    should_warn = (now - self._last_drop_warn_monotonic) >= 30.0
                    if should_warn:
                        self._last_drop_warn_monotonic = now
        if sync_fallback:
            self.log_event(payload)
            return True
        if should_warn:
            logging.getLogger(__name__).warning(
                'Security audit async queue full; dropped %s event(s) so far',
                dropped,
            )
        return False

    def flush(self, timeout: float = 5.0) -> bool:
        """Wait until all currently queued async audit events are persisted."""
        deadline = time.monotonic() + max(0.0, float(timeout))
        with self._async_cond:
            while self._async_pending > 0:
                remaining = deadline - time.monotonic()
                if remaining <= 0:
                    return False
                self._async_cond.wait(timeout=remaining)
        return True

    def shutdown(self, timeout: float = 5.0) -> bool:
        """Drain queued audit events and stop the background writer thread."""
        with self._async_lock:
            self._async_closing = True
        try:
            drained = self.flush(timeout=timeout)
            with self._async_lock:
                worker = self._async_worker
                self._async_worker = None
            if worker is not None and worker.is_alive():
                try:
                    self._async_queue.put_nowait(None)
                except queue.Full:
                    pass
                worker.join(timeout=min(2.0, max(0.1, float(timeout))))
            return drained
        finally:
            with self._async_lock:
                self._async_closing = False

    @contextmanager
    def _cross_process_lock(self, exclusive: bool = True):
        """Serialize audit reads/writes across uvicorn workers and processes."""
        try:
            descriptor = os.open(self.lock_path, os.O_RDWR | os.O_CREAT, 0o600)
        except FileNotFoundError:
            parent = os.path.dirname(self.lock_path)
            if parent:
                os.makedirs(parent, exist_ok=True)
            descriptor = os.open(self.lock_path, os.O_RDWR | os.O_CREAT, 0o600)
        try:
            if stat.S_IMODE(os.fstat(descriptor).st_mode) != 0o600:
                os.fchmod(descriptor, 0o600)
            fcntl.flock(
                descriptor,
                fcntl.LOCK_EX if exclusive else fcntl.LOCK_SH,
            )
            yield
        finally:
            fcntl.flock(descriptor, fcntl.LOCK_UN)
            os.close(descriptor)

    def _audit_key(self) -> bytes:
        from foundation.config import settings

        injected = env_get('GMS_AUDIT_HMAC_KEY', '').strip()
        if injected:
            return _cached_audit_key(
                'env:GMS_AUDIT_HMAC_KEY',
                lambda: injected,
                lambda: self._load_audit_key(injected, None),
            )
        configured = env_get('GMS_AUDIT_HMAC_KEY_FILE', '').strip()
        if configured:
            path = Path(configured)
        else:
            canonical = settings.project_root / 'configs/secrets/audit_hmac.key'
            legacy = settings.data_root / 'secrets/audit_hmac.key'
            path = legacy if not canonical.exists() and legacy.exists() else canonical
        return _cached_audit_key(
            f'file:{path}',
            lambda: _audit_key_fingerprint(path),
            lambda: self._load_audit_key('', path),
        )

    def _load_audit_key(self, injected: str, path: Path | None) -> bytes:
        if injected:
            key = injected.encode('utf-8')
        else:
            if path.exists():
                if stat.S_IMODE(path.stat().st_mode) & 0o077:
                    raise RuntimeError(f'audit HMAC key permissions must be 0600: {path}')
                key = path.read_bytes().strip()
            else:
                # data/ 被重置时自举新审计密钥（生产模式告警：旧审计链
                # 无法用新密钥校验）；文件存在但权限错误仍硬失败。
                if is_production_environment():
                    logging.getLogger(__name__).warning(
                        'audit HMAC key file missing (%s); generated a new '
                        'deployment-local key; previous audit chains cannot '
                        'be verified against it',
                        path,
                    )
                path.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
                key = os.urandom(32).hex().encode('ascii')
                descriptor = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
                try:
                    os.write(descriptor, key + b'\n')
                    os.fsync(descriptor)
                finally:
                    os.close(descriptor)
        if len(key) < 32:
            raise RuntimeError('audit HMAC key must contain at least 32 bytes')
        return key

    def validate_configuration(self) -> None:
        """Load the signing key and reject an already-corrupt audit chain."""

        # Production servers may start several uvicorn workers at once. Key
        # bootstrap uses O_EXCL, so serialize the initial create/read through
        # the same process lock used by audit appends; otherwise two workers
        # can both observe a missing key and one crashes with FileExistsError.
        with self._lock, self._cross_process_lock():
            self._audit_key()
        result = self.verify_chain()
        if not result.get('valid'):
            raise RuntimeError(
                f"security audit chain verification failed at line "
                f"{result.get('line', '?')}: {result.get('error', 'unknown error')}"
            )

    @staticmethod
    def _canonical_record(record: dict[str, Any]) -> bytes:
        unsigned = {key: value for key, value in record.items() if key != 'record_hash'}
        return json.dumps(
            unsigned,
            ensure_ascii=False,
            sort_keys=True,
            separators=(',', ':'),
        ).encode('utf-8')

    def _record_hash(self, record: dict[str, Any]) -> str:
        return hmac.new(
            self._audit_key(),
            self._canonical_record(record),
            hashlib.sha256,
        ).hexdigest()

    def _last_hash_locked(self) -> str:
        if self._head_hash is not None:
            return self._head_hash
        if not os.path.exists(self.log_path):
            return 'GENESIS'
        for raw in reversed(self._tail_lines(1)):
            try:
                record = json.loads(raw)
            except (json.JSONDecodeError, UnicodeDecodeError):
                continue
            value = str(record.get('record_hash') or '')
            if value:
                self._head_hash = value
                return value
        return 'GENESIS'

    def _assert_active_key_matches_head_locked(self) -> str:
        """Reject appends when the current key cannot authenticate the log head.

        Returns the verified head hash (or ``'GENESIS'`` when the log is empty
        or absent) so ``log_event`` can chain directly without a second disk
        read and JSON parse.
        """
        if not os.path.exists(self.log_path):
            return 'GENESIS'
        lines = self._tail_lines(1)
        if not lines:
            return 'GENESIS'
        try:
            record = json.loads(lines[-1])
        except (json.JSONDecodeError, UnicodeDecodeError) as exc:
            raise RuntimeError("cannot append to an invalid audit log head") from exc
        expected_hash = str(record.get("record_hash") or "")
        if not expected_hash or not hmac.compare_digest(
            expected_hash,
            self._record_hash(record),
        ):
            raise RuntimeError(
                "active audit key does not match the current audit log head"
            )
        return expected_hash

    def _tail_lines(self, limit: int) -> list[bytes]:
        """Read at most ``limit`` lines without scanning an ever-growing log."""

        if limit <= 0 or not os.path.exists(self.log_path):
            return []
        block_size = 4096 if limit <= 4 else 64 * 1024
        with open(self.log_path, 'rb') as handle:
            handle.seek(0, os.SEEK_END)
            position = handle.tell()
            chunks: list[bytes] = []
            newline_count = 0
            while position > 0 and newline_count <= limit:
                read_size = min(block_size, position)
                position -= read_size
                handle.seek(position)
                block = handle.read(read_size)
                chunks.append(block)
                newline_count += block.count(b'\n')
        return b''.join(reversed(chunks)).splitlines()[-limit:]

    def _load_parsed_cache(self) -> tuple[list[dict[str, Any]], dict[str, int]]:
        """Return (records_most_recent_first, full_stats), refreshing the
        stat-keyed cache only when the log file has changed."""
        empty_stats = {'total': 0, 'web': 0, 'cli': 0, 'api': 0, 'page_view': 0, 'errors': 0}
        with self._lock:
            try:
                st = os.stat(self.log_path)
            except FileNotFoundError:
                self._cache_mtime = None
                self._cache_records = []
                self._cache_stats = dict(empty_stats)
                return self._cache_records, self._cache_stats

            stamp = (st.st_mtime_ns, st.st_size)
            if self._cache_mtime == stamp and self._cache_records:
                return self._cache_records, self._cache_stats

            with self._cross_process_lock(False):
                try:
                    st = os.stat(self.log_path)
                except FileNotFoundError:
                    self._cache_mtime = None
                    self._cache_records = []
                    self._cache_stats = dict(empty_stats)
                    return self._cache_records, self._cache_stats
                stamp = (st.st_mtime_ns, st.st_size)
                lines = self._tail_lines(self.max_read_lines)

            records: list[dict[str, Any]] = []
            stats = dict(empty_stats)
            for raw_line in reversed(lines):
                try:
                    record = json.loads(raw_line)
                except (json.JSONDecodeError, UnicodeDecodeError):
                    continue

                record_source = record.get('source') or 'unknown'
                record_type = record.get('action_type') or 'api'
                status_code = int(record.get('status_code') or 0)

                stats['total'] += 1
                if record_source in ('web', 'cli'):
                    stats[record_source] += 1
                if record_type in ('api', 'page_view'):
                    stats[record_type] += 1
                if status_code >= 400:
                    stats['errors'] += 1

                records.append(record)

            self._cache_mtime = stamp
            self._cache_records = records
            self._cache_stats = stats
            return records, stats

    @staticmethod
    def redact_sensitive_text(value: str) -> str:
        """Redact credentials embedded inside otherwise non-sensitive text."""

        return redact_sensitive_text(value)

    def sanitize_value(self, key: str, value: Any) -> Any:
        if _WORD_BOUNDARY_PATTERN.search(key):
            return '***REDACTED***'
        if isinstance(value, dict):
            return self.sanitize_mapping(value)
        if isinstance(value, list):
            return [
                self.sanitize_value(key, item)
                for item in value[:50]
            ]
        if isinstance(value, str):
            value = self.redact_sensitive_text(value)
            if len(value) > 300:
                return value[:300] + '...'
        return value

    def sanitize_mapping(self, mapping: dict[str, Any] | None) -> dict[str, Any]:
        if not mapping:
            return {}
        mapping = redact_sensitive_data(mapping, mask='***REDACTED***')
        return {
            str(key): self.sanitize_value(str(key), value)
            for key, value in mapping.items()
        }

    def summarize_json_body(self, body: bytes) -> dict[str, Any]:
        try:
            payload = json.loads(body.decode('utf-8'))
        except Exception as e:
            return {
                'body_type': 'json',
                'parse_error': str(e),
                'preview': self.sanitize_value(
                    'preview',
                    body[:300].decode('utf-8', errors='replace'),
                ),
            }
        if isinstance(payload, dict):
            return {'body_type': 'json', 'data': self.sanitize_mapping(payload)}
        if isinstance(payload, list):
            return {
                'body_type': 'json',
                'data': [self.sanitize_value('items', item) for item in payload[:50]],
                'total_items': len(payload)
            }
        return {'body_type': 'json', 'data': self.sanitize_value('value', payload)}

    def summarize_form_body(self, body: bytes) -> dict[str, Any]:
        parsed = urllib.parse.parse_qs(body.decode('utf-8', errors='replace'), keep_blank_values=True)
        flattened = {
            key: values[0] if len(values) == 1 else values
            for key, values in parsed.items()
        }
        return {'body_type': 'form', 'data': self.sanitize_mapping(flattened)}

    def log_event(self, event: dict[str, Any]) -> dict[str, Any]:
        record = {
            'id': str(uuid4()),
            'timestamp': utc_iso(),
            **self.sanitize_mapping(event),
        }
        with self._lock, self._cross_process_lock():
            head_hash = self._assert_active_key_matches_head_locked()
            rotated_head = self._rotate_if_needed_locked()
            # Another process may have appended since this logger instance last
            # wrote, so chain from the freshly verified on-disk head (or the
            # rotated chain head) rather than a stale process-local cache.
            record['previous_hash'] = rotated_head if rotated_head is not None else head_hash
            record['record_hash'] = self._record_hash(record)
            payload = json.dumps(record, ensure_ascii=False, separators=(',', ':')) + '\n'
            descriptor = os.open(
                self.log_path,
                os.O_WRONLY | os.O_CREAT | os.O_APPEND,
                0o600,
            )
            with os.fdopen(descriptor, 'wb') as handle:
                if stat.S_IMODE(os.fstat(handle.fileno()).st_mode) != 0o600:
                    os.fchmod(handle.fileno(), 0o600)
                handle.write(payload.encode('utf-8'))
                handle.flush()
                os.fsync(handle.fileno())
            self._head_hash = record['record_hash']
            self._cache_mtime = None
        return record

    def _rotate_if_needed_locked(self) -> str | None:
        """日志超限时保留尾部、重建 HMAC 链并备份原文件。"""
        try:
            size = os.path.getsize(self.log_path)
        except OSError:
            return None
        if size <= self.MAX_LOG_BYTES:
            return None

        # Read the whole file, then keep only the most recent tail.
        with open(self.log_path, 'rb') as handle:
            raw = handle.read()
        lines = raw.splitlines()
        if not lines:
            return None
        # Never authenticate previously invalid data by re-signing it during rotation.
        result = self._verify_records(lines)
        if not result['valid']:
            raise RuntimeError(f"cannot rotate invalid audit chain at line {result['line']}: {result['error']}")

        kept: list[dict[str, Any]] = []
        kept_bytes = 0
        for raw_line in reversed(lines):
            if kept_bytes >= self.ROTATE_KEEP_BYTES and kept:
                break
            try:
                rec = json.loads(raw_line)
            except (json.JSONDecodeError, UnicodeDecodeError):
                continue
            kept.append(rec)
            kept_bytes += len(raw_line) + 1
        kept.reverse()

        # Re-hash the retained records onto a fresh chain.
        previous = 'GENESIS'
        out_buf: list[bytes] = []
        for rec in kept:
            unsigned = {
                k: v for k, v in rec.items() if k not in ('record_hash', 'previous_hash')
            }
            unsigned['previous_hash'] = previous
            new_hash = self._record_hash(unsigned)
            unsigned['record_hash'] = new_hash
            previous = new_hash
            out_buf.append(
                json.dumps(unsigned, ensure_ascii=False, separators=(',', ':')).encode('utf-8')
            )

        rotated_path = f'{self.log_path}.rotated'
        # Preserve the original file first (don't unlink the only copy).
        # Overwrite any prior rotated backup so we don't accumulate them —
        # rotation can fire repeatedly across a long-running process.
        # os.open + 0o600 avoids a umask window where the backup (which
        # carries usernames/IPs) is briefly world-readable.
        descriptor = os.open(
            rotated_path, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600,
        )
        with os.fdopen(descriptor, 'wb') as handle:
            handle.write(raw)
        os.chmod(rotated_path, 0o600)

        log_dir = os.path.dirname(os.path.abspath(self.log_path)) or '.'
        tmp_fd, tmp_path = tempfile.mkstemp(prefix='.security_audit-', suffix='.tmp', dir=log_dir)
        try:
            with os.fdopen(tmp_fd, 'wb') as handle:
                for line in out_buf:
                    handle.write(line + b'\n')
                handle.flush()
                os.fsync(handle.fileno())
            os.chmod(tmp_path, 0o600)
            os.replace(tmp_path, self.log_path)
        except BaseException:
            try:
                os.unlink(tmp_path)
            except OSError:
                pass
            raise
        # Drop the in-memory head hash: the next write re-seeds it from the
        # new tail.
        self._head_hash = previous
        self._cache_mtime = None
        return previous

    def verify_chain(self) -> dict[str, Any]:
        """Verify that every record belongs to one uninterrupted signed chain."""
        if self._async_worker is not None:
            self.flush(timeout=2.0)
        with self._lock, self._cross_process_lock(False):
            if not os.path.exists(self.log_path):
                return {'valid': True, 'signed_records': 0, 'legacy_records': 0}
            with open(self.log_path, 'rb') as handle:
                return self._verify_records(handle)

    def _verify_records(self, lines) -> dict[str, Any]:
        """Verify records from a snapshot while the caller holds the file lock."""
        previous = 'GENESIS'
        signed_records = 0
        for line_number, line in enumerate(lines, start=1):
            try:
                record = json.loads(line)
            except (json.JSONDecodeError, UnicodeDecodeError):
                return {'valid': False, 'line': line_number, 'error': 'invalid JSON'}
            if not isinstance(record, dict):
                return {'valid': False, 'line': line_number, 'error': 'invalid audit record'}
            expected_hash = record.get('record_hash')
            if not isinstance(expected_hash, str) or not expected_hash:
                return {'valid': False, 'line': line_number, 'error': 'unsigned audit record'}
            if record.get('previous_hash') != previous:
                return {'valid': False, 'line': line_number, 'error': 'previous hash mismatch'}
            actual_hash = self._record_hash(record)
            if not re.fullmatch(r'[0-9a-f]{64}', expected_hash) or not hmac.compare_digest(expected_hash, actual_hash):
                return {'valid': False, 'line': line_number, 'error': 'record HMAC mismatch'}
            previous = expected_hash
            signed_records += 1
        return {
            'valid': True,
            'signed_records': signed_records,
            'legacy_records': 0,
            'head_hash': previous,
        }

    def compact_record(self, record: dict[str, Any]) -> dict[str, Any]:
        keys = (
            'id',
            'timestamp',
            'action_type',
            'source',
            'operation',
            'method',
            'path',
            'page',
            'status_code',
            'duration_ms',
            'client_ip',
            'client_id',
            'username',
            'user_id',
            'actor_id',
            'owner_id',
            'host_id',
            'authority_type',
            'elevated_by_user_id',
            'query',
            'error',
        )
        return {key: record.get(key) for key in keys if key in record}

    def read_events(
        self,
        limit: int = 200,
        offset: int = 0,
        source: str | None = None,
        action_type: str | None = None,
        query: str | None = None,
    ) -> dict[str, Any]:
        limit = max(1, min(int(limit or 200), 1000))
        offset = max(0, int(offset or 0))
        empty_stats = {'total': 0, 'web': 0, 'cli': 0, 'api': 0, 'page_view': 0, 'errors': 0}

        if self._async_worker is not None:
            self.flush(timeout=2.0)

        cached_records, stats = self._load_parsed_cache()
        if not cached_records:
            return {'records': [], 'stats': empty_stats, 'offset': offset, 'limit': limit, 'has_more': False}

        query_lower = (query or '').strip().lower()
        records: list[dict[str, Any]] = []
        skipped = 0
        has_more = False
        # 缓存记录已按时间倒序，直接在内存中过滤。
        for record in cached_records:
            record_source = record.get('source') or 'unknown'
            record_type = record.get('action_type') or 'api'

            if source and record_source != source:
                continue
            if action_type and record_type != action_type:
                continue
            if query_lower:
                haystack = ' '.join(
                    str(record.get(key, ''))
                    for key in ('username', 'client_ip', 'method', 'path', 'page', 'operation', 'user_agent')
                ).lower()
                if query_lower not in haystack:
                    continue

            if skipped < offset:
                skipped += 1
                continue
            if len(records) == limit:
                has_more = True
                break
            records.append(self.compact_record(record))

        return {
            'records': records,
            'stats': stats,
            'offset': offset,
            'limit': limit,
            'has_more': has_more,
        }

    def get_event(self, event_id: str) -> dict[str, Any] | None:
        if not event_id:
            return None
        if self._async_worker is not None:
            self.flush(timeout=2.0)
        if not os.path.exists(self.log_path):
            return None

        with self._lock, self._cross_process_lock(False):
            lines = self._tail_lines(self.max_read_lines)

        for raw_line in reversed(lines):
            try:
                record = json.loads(raw_line)
            except (json.JSONDecodeError, UnicodeDecodeError):
                continue
            if record.get('id') == event_id:
                return record
        return None


def classify_request_source(user_agent: str, path: str) -> str:
    """Classify request as browser web traffic or CLI/API tool traffic."""
    ua = (user_agent or '').lower()
    cli_markers = (
        'curl',
        'wget',
        'httpie',
        'python-requests',
        'python-urllib',
        'go-http-client',
        'java/',
        'okhttp',
        'libwww-perl',
    )
    if any(marker in ua for marker in cli_markers):
        return 'cli'
    if path.startswith('/api/') and 'mozilla' not in ua:
        return 'cli'
    return 'web'


security_audit_logger = SecurityAuditLogger()
