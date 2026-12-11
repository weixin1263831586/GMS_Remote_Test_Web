"""Saved-report parse task.

The parse reads a report the account already owns. The registry is the status
record: queued, parsing, a summary checkpoint, optional device-log reading,
then a terminal outcome. ``summary_ready`` and ``reading_device_log`` survive
an executor crash so the same actor can reclaim them. The parse does not
resume inside a log file; the next attempt re-reads from the checkpoint status.
"""

from __future__ import annotations

import hashlib
import json
import logging
import sqlite3
from collections.abc import Mapping, Sequence
from pathlib import Path
from typing import Any

from foundation.error_model import ApiError
from foundation.task_execution import OwnedExecution
from foundation.task_lifecycle import TaskKindContract, TaskPhase, TaskScope, register_task_kind
from foundation.task_mirror import bound_task_registry
from foundation.task_registry import TaskRegistryError


logger = logging.getLogger(__name__)

KIND = 'report_parse'
PARSER_VERSION = 'report-parser/2'
DEVICE_LOG_VERSION = 'device-log/1'

REPORT_PARSE = register_task_kind(
    TaskKindContract(
        kind=KIND,
        scope=TaskScope.ACCOUNT,
        transitions={
            'queued': {'parsing', 'stopping', 'failed'},
            'parsing': {'summary_ready', 'completed', 'stopping', 'failed'},
            'summary_ready': {'reading_device_log', 'completed', 'stopping', 'failed'},
            'reading_device_log': {'completed', 'stopping', 'failed'},
            'stopping': {'cancelled', 'failed'},
        },
        phases={
            'queued': TaskPhase.QUEUED,
            'parsing': TaskPhase.RUNNING,
            'summary_ready': TaskPhase.RUNNING,
            'reading_device_log': TaskPhase.RUNNING,
            'stopping': TaskPhase.STOPPING,
            'completed': TaskPhase.SUCCEEDED,
            'failed': TaskPhase.FAILED,
            'cancelled': TaskPhase.CANCELLED,
        },
        terminal=frozenset({'completed', 'failed', 'cancelled'}),
        resumable=frozenset({'summary_ready', 'reading_device_log'}),
        cancellable=frozenset({'queued', 'parsing', 'summary_ready', 'reading_device_log'}),
        idempotent_updates=True,
        startup_recovery=True,
    )
)


def _sha256_file(path: Path) -> str:
    digest = hashlib.sha256()
    with path.open('rb') as handle:
        while chunk := handle.read(1024 * 1024):
            digest.update(chunk)
    return digest.hexdigest()


def compute_report_input_digests(
    result_dir: str | Path,
    extra_paths: Sequence[str | Path] = (),
) -> dict[str, str]:
    """Build deterministic SHA-256 digests for report input files across result/log paths."""
    digests: dict[str, str] = {}
    seen_real: set[Path] = set()

    def _collect(root: Path, prefix: str) -> None:
        if not root.exists() or root.is_symlink():
            return
        if root.is_file():
            resolved = root.resolve()
            if resolved not in seen_real:
                seen_real.add(resolved)
                digests[f'{prefix}:{root.name}'] = _sha256_file(root)
            return
        if root.is_dir():
            files = sorted(
                (p for p in root.rglob('*') if p.is_file() and not p.is_symlink()),
                key=lambda p: p.relative_to(root).as_posix(),
            )
            for item in files:
                resolved = item.resolve()
                if resolved in seen_real:
                    continue
                seen_real.add(resolved)
                rel = item.relative_to(root).as_posix()
                digests[f'{prefix}:{rel}'] = _sha256_file(item)

    if result_dir:
        _collect(Path(result_dir), 'result')
    for idx, extra in enumerate(extra_paths):
        if extra:
            _collect(Path(extra), f'extra{idx}')
    return digests


def _manifest_sha256(input_digests: Mapping[str, str]) -> str:
    encoded = json.dumps(sorted(input_digests.items()), separators=(',', ':'), ensure_ascii=False)
    return hashlib.sha256(encoded.encode('utf-8')).hexdigest()


def _brief_summary(summary: dict[str, Any] | None) -> dict[str, int]:
    source = summary or {}
    brief = {}
    for name in ('total', 'pass', 'failed'):
        try:
            brief[name] = int(source.get(name) or 0)
        except (TypeError, ValueError):
            brief[name] = 0
    return brief


class ReportParseTracker:
    """Fenced report parse record.

    ``inactive()`` is the declared variant for a parse that holds no durable
    execution record (an unauthenticated caller, or a deliberate isolated
    load): it never claims execution authority and never advances a task.
    An active tracker, by contrast, requires a bound registry and a complete
    identity — it never downgrades itself to isolated work.
    """

    def __init__(
        self,
        owner_id: str,
        actor_id: str,
        report_id: str,
        result_dir: str,
        *,
        resumable_checkpoint: bool = True,
        input_digests: dict[str, str] | None = None,
        input_paths: Sequence[str | Path] = (),
        parser_version: str = PARSER_VERSION,
        device_log_version: str = DEVICE_LOG_VERSION,
    ):
        self.owner_id = str(owner_id or '').strip()
        self.actor_id = str(actor_id or '').strip()
        self.report_id = str(report_id or '').strip()
        self.result_dir = str(result_dir or '')
        self.resumable_checkpoint = resumable_checkpoint
        self.input_digests = (
            dict(input_digests)
            if input_digests is not None
            else compute_report_input_digests(self.result_dir, input_paths)
        )
        self.parser_version = str(parser_version or PARSER_VERSION)
        self.device_log_version = str(device_log_version or DEVICE_LOG_VERSION)
        self.execution: OwnedExecution | None = None
        self.declared_inactive = False
        self._stage_artifacts: dict[str, Any] = {}
        self.invalidated_checkpoint_task_id: str | None = None

    @classmethod
    def inactive(cls) -> ReportParseTracker:
        tracker = cls('', '', '', '')
        tracker.declared_inactive = True
        return tracker

    def _expected_payload(self) -> dict[str, Any]:
        return {
            'report_id': self.report_id,
            'result_dir': self.result_dir,
            'input_digests': self.input_digests,
            'input_manifest_sha256': _manifest_sha256(self.input_digests),
            'parser_version': self.parser_version,
            'device_log_version': self.device_log_version,
        }

    def _checkpoint_matches(self, existing: Any) -> bool:
        payload = existing.payload if isinstance(existing.payload, dict) else {}
        expected_manifest = _manifest_sha256(self.input_digests)
        if (
            payload.get('report_id') != self.report_id
            or payload.get('result_dir') != self.result_dir
            or payload.get('input_digests') != self.input_digests
            or payload.get('input_manifest_sha256') != expected_manifest
            or payload.get('parser_version') != self.parser_version
            or payload.get('device_log_version') != self.device_log_version
        ):
            return False
        stored = existing.result if isinstance(existing.result, dict) else {}
        return (
            stored.get('report_id') == self.report_id
            and stored.get('parser_version') == self.parser_version
            and stored.get('device_log_version') == self.device_log_version
            and stored.get('input_manifest_sha256') == expected_manifest
            and isinstance(stored.get('stage_artifacts'), dict)
        )

    def _stage_result(self, *, summary: dict[str, int] | None = None) -> dict[str, Any]:
        payload: dict[str, Any] = {
            'report_id': self.report_id,
            'parser_version': self.parser_version,
            'device_log_version': self.device_log_version,
            'input_manifest_sha256': _manifest_sha256(self.input_digests),
            'stage_artifacts': dict(self._stage_artifacts),
        }
        if summary is not None:
            payload['summary'] = summary
        elif (
            isinstance(self._stage_artifacts.get('summary_ready'), dict)
            and 'summary' in self._stage_artifacts['summary_ready']
        ):
            payload['summary'] = dict(self._stage_artifacts['summary_ready']['summary'])
        return payload

    def open(self) -> None:
        if self.declared_inactive:
            return
        registry = bound_task_registry()
        if registry is None:
            raise ApiError.dependency_unavailable('Report parse requires the task registry')
        if not self.owner_id or not self.actor_id or not self.report_id:
            raise ApiError.forbidden('Report parse requires explicit Owner, Actor and report identity')
        existing = self._resumable(registry) if self.resumable_checkpoint else None
        if existing is not None:
            try:
                record = registry.reclaim_execution(
                    existing.task_id,
                    owner_id=self.owner_id,
                    actor_id=self.actor_id,
                )
            except TaskRegistryError as exc:
                raise ApiError.conflict('Report checkpoint cannot be reclaimed') from exc
            if record.execution is None:
                raise ApiError.dependency_unavailable('Report parse execution was not reclaimed')
            if self._checkpoint_matches(existing):
                self.execution = OwnedExecution.attach(record, record.execution)
                self._stage_artifacts = dict((record.result or {}).get('stage_artifacts') or {})
                return
            # Input bytes, parser/device_log version, directory, or stage artifacts
            # drifted: fail the stale checkpoint and restart parsing from scratch.
            stale = OwnedExecution.attach(record, record.execution)
            stale.fail('checkpoint_invalidated')
            self.invalidated_checkpoint_task_id = existing.task_id
        self.execution = OwnedExecution(
            KIND,
            self.owner_id,
            self.actor_id,
            payload=self._expected_payload(),
        )
        self.execution.open()
        self.execution.mark('parsing')

    def _active_execution(self) -> OwnedExecution | None:
        execution = self.execution
        if execution is not None and not execution.engaged:
            raise ApiError.dependency_unavailable('Report parse execution was lost')
        return execution

    def checkpoint(
        self,
        summary: dict[str, Any] | None,
        *,
        artifact_metadata: dict[str, Any] | None = None,
    ) -> None:
        execution = self._active_execution()
        if execution is None:
            return
        if execution.status not in {'queued', 'parsing', 'summary_ready'}:
            return
        if execution.status == 'queued':
            execution.mark('parsing')
        brief = _brief_summary(summary)
        self._stage_artifacts['summary_ready'] = {
            'summary': brief,
            **(artifact_metadata or {}),
        }
        execution.mark('summary_ready', result=self._stage_result(summary=brief))

    def begin_device_log(self, *, artifact_metadata: dict[str, Any] | None = None) -> None:
        execution = self._active_execution()
        if execution is None or execution.status != 'summary_ready':
            return
        self._stage_artifacts['reading_device_log'] = dict(artifact_metadata or {'started': True})
        execution.mark('reading_device_log', result=self._stage_result())

    def complete(self, *, artifact_metadata: dict[str, Any] | None = None) -> None:
        execution = self._active_execution()
        if execution is None:
            return
        if execution.status == 'parsing' and self.resumable_checkpoint:
            self._stage_artifacts.setdefault('summary_ready', {'summary': _brief_summary(None)})
            execution.mark('summary_ready', result=self._stage_result())
        if execution.status in {'parsing', 'summary_ready', 'reading_device_log'}:
            # Keep the durable stage/version checkpoint in the terminal receipt.
            if artifact_metadata is not None:
                self._stage_artifacts['completed'] = dict(artifact_metadata)
            result = self._stage_result() if (self.resumable_checkpoint or artifact_metadata is not None) else None
            execution.mark('completed', result=result)

    def cancel_after_exit(self) -> None:
        """Close a cancelled request only after its owned work has drained."""
        execution = self.execution
        if execution is None or not execution.engaged:
            return
        try:
            execution.request_cancel()
            if execution.status == 'stopping':
                execution.confirm_stop()
            else:
                execution.fail('request_cancelled')
        except (ApiError, TaskRegistryError, OSError, sqlite3.Error):
            logger.exception('Unable to confirm cancelled report parse')

    def fail(self, reason: str) -> None:
        if self.execution is not None:
            self.execution.fail(reason)

    def _resumable(self, registry):
        try:
            records = registry.list_tasks(
                owner_id=self.owner_id,
                kind=KIND,
                statuses=('summary_ready', 'reading_device_log'),
            )
        except (OSError, sqlite3.Error) as exc:
            logger.exception('Unable to look up a resumable report parse')
            raise ApiError.dependency_unavailable('Report checkpoint lookup failed') from exc
        for record in records:
            if record.payload.get('report_id') == self.report_id and record.actor_id == self.actor_id:
                return record
        return None


def reclaim_report_parse(task_id: str, owner_id: str, actor_id: str) -> OwnedExecution:
    """Take over one stored checkpoint. The caller finishes or fails it."""
    registry = bound_task_registry()
    if registry is None:
        raise ApiError.dependency_unavailable('Task registration is unavailable')
    record = registry.reclaim_execution(task_id, owner_id=owner_id, actor_id=actor_id)
    if record.execution is None:
        raise ApiError.dependency_unavailable('Report parse execution was not reclaimed')
    return OwnedExecution.attach(record, record.execution)
