"""Sanitization and mapping helpers for run-scoped system events.

System events are a bounded diagnostic stream that keeps the run's operational
skeleton: every stage transition (Controller state machine), Worker command
lifecycle, staging/flash/recovery receipts, lease recovery, cleanup and
terminal failures. Poll observations for the same status stay only in the run
log so the stream is not drowned by heartbeats of a long stage. Free-form text
and payloads are persisted only after credentials, absolute filesystem paths
and device-serial-like identifiers are masked; the read API redacts again as
defense in depth.

``MAPPING_VERSION`` changes the derivation contract. The store rebuilds only
the derived rows (``dedup_key`` prefixed ``event:``) when it sees a stale
version, so explicitly recorded Controller/Worker events survive the upgrade.
"""

from __future__ import annotations

import json
import re
from typing import Any

from foundation.security.redaction import is_sensitive_field, redact_sensitive_text


# Bump whenever system_event_from_run_event would derive different content so
# existing runs get their derived system rows rebuilt once.
MAPPING_VERSION = 2
DERIVED_DEDUP_PREFIX = 'event:'


MAX_RUN_SYSTEM_EVENTS = 500
_MAX_MESSAGE_CHARS = 2000
_MAX_PAYLOAD_KEYS = 32
_MAX_PAYLOAD_DEPTH = 4
_MAX_PAYLOAD_STRING = 500
_MAX_STAGE_CHARS = 64
_MAX_SOURCE_CHARS = 96
_MAX_COMPONENT_CHARS = 32

LEVELS = ('info', 'warning', 'error')
COMPONENTS = ('controller', 'worker', 'cluster', 'build', 'orchestrator')

_EXTRA_SENSITIVE_KEY = re.compile(r'wifi', re.IGNORECASE)
_CONTROL_CHARS = re.compile(r'[\x00-\x08\x0b\x0c\x0e-\x1f\x7f]')
_ABSOLUTE_PATH = re.compile(
    r'(?<![\w:])/(?:home|tmp|var|opt|usr|root|etc|srv|mnt|data|run|dev|proc|'
    r'sys|media|private|workspace|Users)(?:/[^\s\'"<>|,;:)\]]*)?',
)
_RELATIVE_PATH = re.compile(r'(?<![\w:])(?:\.\.?/)+(?:[A-Za-z0-9._-]+/)*[A-Za-z0-9._-]*')
_WINDOWS_PATH = re.compile(r'(?<![A-Za-z0-9])[A-Za-z]:\\[^\s\'"<>|,;)\]]+')
_SERIAL_LIKE = re.compile(
    r'(?<![A-Za-z0-9_-])(?=[A-Za-z0-9_-]{6,64}(?![A-Za-z0-9_-]))'
    r'(?=[A-Za-z0-9_-]*\d)[A-Za-z][A-Za-z0-9_-]{5,63}(?![A-Za-z0-9_-])',
)
_CORRELATION_PREFIXES = (
    'ats_', 'ats-', 'job-', 'cmd-', 'req-', 'trace-', 'claim-', 'fw-',
    'build-', 'device-', 'report-', 'usr_', 'automation:', 'worker-',
)


def normalize_level(value: object) -> str:
    raw = str(value or 'info').strip().lower()
    if 'error' in raw or 'fail' in raw or 'critical' in raw:
        return 'error'
    if 'warn' in raw:
        return 'warning'
    return 'info'


def sanitize_system_message(value: object) -> str:
    """Return one bounded single-line message with secrets, paths and serials masked."""
    text = str(value or '')
    text = _CONTROL_CHARS.sub('', text)
    text = text.replace('\r\n', '\n').replace('\r', '\n')
    text = re.sub(r'\s*\n+\s*', ' | ', text).strip()
    text = redact_sensitive_text(text)
    text = _WINDOWS_PATH.sub('/…', text)
    text = _ABSOLUTE_PATH.sub('/…', text)
    text = _RELATIVE_PATH.sub('/…', text)

    def mask_serial(match: re.Match[str]) -> str:
        token = match.group(0)
        lowered = token.lower()
        if lowered.startswith(_CORRELATION_PREFIXES):
            return token
        return '***'

    text = _SERIAL_LIKE.sub(mask_serial, text)
    if len(text) > _MAX_MESSAGE_CHARS:
        text = text[:_MAX_MESSAGE_CHARS - 1] + '…'
    return text


def _sanitize_value(value: Any, depth: int = 0) -> Any:
    if depth >= _MAX_PAYLOAD_DEPTH:
        return None
    if isinstance(value, dict):
        cleaned: dict[str, Any] = {}
        for index, (key, child) in enumerate(value.items()):
            if index >= _MAX_PAYLOAD_KEYS:
                break
            name = str(key)[:64]
            if (is_sensitive_field(name) or _EXTRA_SENSITIVE_KEY.search(name)) and not name.lower().endswith(
                ('count', 'counts', 'total')
            ):
                cleaned[name] = '***'
                continue
            cleaned[name] = _sanitize_value(child, depth + 1)
        return cleaned
    if isinstance(value, (list, tuple)):
        return [_sanitize_value(item, depth + 1) for item in list(value)[:_MAX_PAYLOAD_KEYS]]
    if isinstance(value, bool) or value is None:
        return value
    if isinstance(value, (int, float)):
        return value
    text = sanitize_system_message(value)
    return text[:_MAX_PAYLOAD_STRING]


def sanitize_payload(payload: object) -> dict[str, Any]:
    """Bound and sanitize a structured payload before persistence."""
    if not isinstance(payload, dict):
        return {}
    cleaned = _sanitize_value(payload)
    return cleaned if isinstance(cleaned, dict) else {}


def decode_payload(raw: object) -> dict[str, Any]:
    if isinstance(raw, dict):
        return raw
    try:
        value = json.loads(str(raw or '{}'))
    except (TypeError, ValueError):
        return {}
    return value if isinstance(value, dict) else {}


def _selected_payload(payload: dict[str, Any], keys: tuple[str, ...]) -> dict[str, Any]:
    return {key: payload[key] for key in keys if key in payload and payload[key] not in (None, '')}


def system_event_from_run_event(event: dict[str, Any]) -> dict[str, Any] | None:
    """Derive a system-level event from one automation run event, or None.

    Every stage transition is mirrored regardless of level: the transition
    chain is the skeleton an operator reads the system log against. Repeated
    stage polls stay only in the run log unless they carry a warning/error, and
    recovery/cleanup receipts, stage retries and errors are always mirrored.
    """
    event_type = str(event.get('event_type') or 'log')
    level = normalize_level(event.get('level'))
    stage = str(event.get('stage') or '')
    message = str(event.get('message') or '')
    payload = decode_payload(event.get('payload_json'))
    dedup_key = f"event:{event.get('id', '')}" if event.get('id') is not None else ''

    if event_type == 'run.recovered':
        return {
            'component': 'controller',
            'stage': 'recovery',
            'level': 'warning',
            'source': 'lease',
            'message': 'Controller 回收了过期的自动化执行租约',
            'payload': _selected_payload(payload, (
                'generation', 'status', 'recovery_count', 'lease_expired_seconds',
                'previous_fence', 'new_fence',
            )),
            'dedup_key': dedup_key,
        }
    if event_type == 'run.resource_cleanup':
        return {
            'component': 'controller',
            'stage': 'resource_cleanup',
            'level': level if level != 'info' else 'info',
            'source': 'reservation',
            'message': message or ('设备预约已释放' if level == 'info' else '设备预约释放失败'),
            'payload': _selected_payload(payload, ('state', 'code', 'error', 'reviewed_by')),
            'dedup_key': dedup_key,
        }
    if event_type == 'run.fence_released':
        return {
            'component': 'controller',
            'stage': 'recovery',
            'level': 'warning',
            'source': 'lease',
            'message': message or 'Controller released an orphaned automation fence',
            'payload': _selected_payload(payload, ('reason', 'released_fence')),
            'dedup_key': dedup_key,
        }
    if event_type == 'run.transition':
        from_status = str(payload.get('from_status') or event.get('from_status') or '')
        to_status = str(payload.get('to_status') or event.get('to_status') or stage)
        prefix = f'{from_status or "-"} -> {to_status}' if to_status else stage
        return {
            'component': 'orchestrator',
            'stage': to_status or stage or 'transition',
            'level': level,
            'source': 'state_machine',
            'message': f'{prefix}: {message}' if message else prefix,
            'payload': _selected_payload(payload, (
                'from_status', 'to_status', 'reconcile_required', 'retry_exhausted',
                'attempts', 'command_id', 'flash_command_id', 'aoa_command_id',
                'cluster_job_id', 'report_id',
            )),
            'dedup_key': dedup_key,
        }
    if event_type == 'stage.poll':
        if level == 'info':
            return None
        return {
            'component': 'orchestrator',
            'stage': stage or 'poll',
            'level': level,
            'source': 'poll',
            'message': message or '阶段轮询异常',
            'payload': _selected_payload(payload, ('error', 'retry_exhausted', 'attempts', 'reconcile_required')),
            'dedup_key': dedup_key,
        }
    if event_type in {'log', 'stage.retry'} and level != 'info':
        return {
            'component': 'orchestrator' if event_type == 'stage.retry' else 'controller',
            'stage': stage or event_type,
            'level': level,
            'source': event_type,
            'message': message or '系统异常',
            'payload': _selected_payload(payload, ('attempts', 'max_attempts', 'next_at', 'error')),
            'dedup_key': dedup_key,
        }
    return None
