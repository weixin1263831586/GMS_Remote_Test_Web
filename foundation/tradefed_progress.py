"""Best-effort log telemetry, separate from authoritative archived test results."""

from __future__ import annotations

import json
import re


_ABI_PATTERN = r'(?:arm64-v8a|armeabi-v7a|x86_64|x86)'
_ABI_ONLY = re.compile(rf'^{_ABI_PATTERN}$')
# Tradefed prints "Running module arm64-v8a CtsFooTestCases": the ABI is the
# shard suffix, not the module name. Capture it separately so UI rows name the
# real module.
_START = re.compile(
    rf'(?:starting|running|executing)\s+(?:test\s+)?module[\s:\[]+'
    rf'(?:(?P<abi>{_ABI_PATTERN})\s+)?(?P<module>[A-Za-z0-9_.-]+)',
    re.I,
)
_MODULE = re.compile(
    rf'(?:(?P<abi>{_ABI_PATTERN})\s+)?(?P<module>(?:Cts|Gts|Vts|Sts)[A-Za-z0-9_.-]+)'
)
# Completion words only count as standalone tokens: a path such as
# ``.download-completed`` or a flag ``completed=false`` is not a module result.
_COMPLETE = re.compile(
    r'(?:^|\s)(?:completed|finished|done)(?=\s|$|[:=])|\bpassed\s*[:=]', re.I,
)


def parse_progress_line(line: str) -> dict | None:
    line = line[:4096]
    if line.startswith('[GMS_PREP] '):
        try:
            value = json.loads(line[11:])
        except ValueError:
            return None
        if isinstance(value, dict) and value.get('state') in ('running', 'completed', 'failed'):
            return {key: str(value.get(key, ''))[:256] for key in ('action', 'device', 'state')} | {'kind': 'preparation'}
    start = _START.search(line)
    module = _MODULE.search(line)
    if not start and not module:
        return None
    complete = bool(_COMPLETE.search(line))
    if not start and not complete and not re.search(r'\[\d+/\d+\]', line):
        return None
    name = (start.group('module') if start else '') or (module.group('module') if module else '')
    abi = (start.group('abi') if start else '') or (module.group('abi') if module else '') or ''
    if not name or (_ABI_ONLY.match(name) and not abi):
        # A bare ABI token ("Running module arm64-v8a") names no module; do not
        # invent a module row for it.
        return None
    result = {'kind': 'module', 'module': name, 'abi': abi,
              'state': 'running' if start or not complete else 'completed'}
    for field in ('passed', 'failed'):
        match = re.search(rf'\b{field}\s*[:=]\s*(\d+)', line, re.I)
        if not match:
            match = re.search(rf'\b(\d+)\s+(?:tests?\s+)?{field}\b', line, re.I)
        if match:
            result[field] = min(int(match[1]), 10**9)
    return result
