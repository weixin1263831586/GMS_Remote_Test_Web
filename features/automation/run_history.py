"""Small, durable result snapshots and owner-scoped history queries."""

from __future__ import annotations

import base64
import binascii
import json
import os
import shlex
from typing import Any
from urllib.parse import urlsplit, urlunsplit

from foundation.security.redaction import is_sensitive_field, redact_sensitive_data
from foundation.task_runtime.execution_spec import (
    ExecutionSpecError,
    build_argv_from_spec,
    build_preview_argv,
)
from foundation.tradefed.execution_options import PREPARATION_TEMPLATES

from .build_inputs import build_parameters, has_build_config
from .models import TERMINAL_STATUSES


RESULT_OUTCOMES = frozenset({'passed', 'failed', 'incomplete', 'unknown'})


def _extract_non_negative_int(source: dict[str, Any], *aliases: str) -> int | None:
    value = next((source[key] for key in aliases if key in source), None)
    if isinstance(value, bool) or not isinstance(value, (int, str)):
        return None
    try:
        number = int(value)
    except ValueError:
        return None
    return number if number >= 0 else None


def _extract_module_error_summary(summary: dict[str, Any]) -> str:
    raw_single = summary.get('module_error')
    if isinstance(raw_single, str) and raw_single.strip():
        return ' '.join(raw_single.split())[:300]
    raw_list = summary.get('module_errors')
    if not isinstance(raw_list, list):
        return ''
    for item in raw_list:
        if isinstance(item, dict):
            module = str(item.get('module') or '').strip()
            reason = ' '.join(str(item.get('reason') or '').split())
            if module and reason:
                return f'{module}: {reason}'[:300]
            if reason:
                return reason[:300]
            if module:
                return f'{module}: module did not finish'[:300]
        elif isinstance(item, str) and item.strip():
            return ' '.join(item.split())[:300]
    return ''


def report_snapshot(payload: Any) -> dict[str, Any]:
    """Keep explicit report counts; execution completion never implies a pass."""
    if not isinstance(payload, dict):
        return {}
    for wrapper in ('response', 'data'):
        if isinstance(payload.get(wrapper), dict):
            return report_snapshot(payload[wrapper])
    summary = payload.get('summary')
    if not isinstance(summary, dict):
        return {}
    counts = {}
    for target, aliases in {
        'total': ('total',), 'passed': ('pass', 'passed'), 'failed': ('failed', 'fail'),
    }.items():
        number = _extract_non_negative_int(summary, *aliases)
        if number is not None:
            counts[target] = number
    if not counts:
        return {}
    module_counts: dict[str, int] = {}
    for target in ('modules_done', 'modules_total'):
        number = _extract_non_negative_int(summary, target)
        if number is not None:
            module_counts[target] = number
    module_error = _extract_module_error_summary(summary)
    modules_incomplete = (
        'modules_total' in module_counts
        and module_counts['modules_total'] > 0
        and module_counts.get('modules_done', -1) < module_counts['modules_total']
    ) or bool(module_error)
    complete = (
        all(key in counts for key in ('total', 'passed', 'failed'))
        and counts['total'] > 0
        and counts['passed'] + counts['failed'] == counts['total']
        and not modules_incomplete
    )
    outcome = 'failed' if counts.get('failed', 0) > 0 else 'incomplete'
    if complete and counts['failed'] == 0:
        outcome = 'passed'
    details = payload.get('details')
    details = details if isinstance(details, dict) else {}
    snapshot: dict[str, Any] = {
        **counts, **module_counts, 'outcome': outcome, 'counts_complete': complete,
        **{key: str(details[key])[:256] for key in ('suite_version', 'android_version')
           if details.get(key)},
    }
    if module_error:
        snapshot['module_error'] = module_error
    return snapshot


def encode_run_cursor(run: dict[str, Any]) -> str:
    value = json.dumps([run['created_at'], run['id']], separators=(',', ':'))
    return base64.urlsafe_b64encode(value.encode()).decode().rstrip('=')


def decode_run_cursor(cursor: str) -> tuple[str, str]:
    try:
        if not cursor or len(cursor) > 2048:
            raise ValueError('Invalid run cursor')
        raw = base64.b64decode(cursor + '=' * (-len(cursor) % 4), altchars=b'-_', validate=True)
        value = json.loads(raw)
        if not isinstance(value, list) or len(value) != 2:
            raise ValueError('Invalid run cursor')
        if not all(isinstance(item, str) and item for item in value):
            raise ValueError('Invalid run cursor')
        return value[0], value[1]
    except (ValueError, UnicodeDecodeError, binascii.Error) as exc:
        raise ValueError('Invalid run cursor') from exc


def history_predicate(
    *, status: str = '', created_by: str = '', query: str = '',
    profile_id: str = '', worker_id: str = '', outcome: str = '',
    reports_only: bool = False, cursor: str = '',
) -> tuple[str, list[Any]]:
    clauses, values = [], []
    if status == 'running':
        terminal = sorted(TERMINAL_STATUSES)
        clauses.append('status NOT IN (' + ','.join('?' for _ in terminal) + ')')
        values.extend(terminal)
    elif status == 'failed':
        failures = sorted(TERMINAL_STATUSES - {'completed', 'cancelled'})
        clauses.append('status IN (' + ','.join('?' for _ in failures) + ')')
        values.extend(failures)
    elif status == 'testing':
        clauses.append("status IN ('testing', 'test_running')")
    elif status:
        clauses.append('status = ?')
        values.append(status)
    for column, value in (('created_by', created_by), ('profile_id', profile_id), ('worker_id', worker_id)):
        if value:
            clauses.append(f'{column} = ?')
            values.append(value)
    if query:
        columns = (
            'id', 'profile_id', 'project', 'branch', 'worker_id', 'devices_json',
            'artifact_path', 'gerrit_change_id', 'gerrit_subject', 'retry_of_run_id',
        )
        clauses.append('(' + ' OR '.join(f'instr(lower({column}), lower(?)) > 0' for column in columns) + ')')
        values.extend([query] * len(columns))
    if outcome:
        if outcome not in RESULT_OUTCOMES:
            raise ValueError('Invalid test outcome')
        clauses.append("COALESCE(json_extract(CASE WHEN json_valid(test_summary_json) "
                       "THEN test_summary_json ELSE '{}' END, '$.outcome'), 'unknown') = ?")
        values.append(outcome)
    if reports_only:
        clauses.append("report_timestamp != ''")
    if cursor:
        created_at, run_id = decode_run_cursor(cursor)
        clauses.append('(created_at < ? OR (created_at = ? AND id < ?))')
        values.extend((created_at, created_at, run_id))
    return (' WHERE ' + ' AND '.join(clauses) if clauses else ''), values


def decorate_run_summary(run: dict[str, Any]) -> dict[str, Any]:
    try:
        summary = json.loads(run.pop('test_summary_json', '{}'))
    except (ValueError, TypeError):
        summary = {}
    run['test_summary'] = summary if isinstance(summary, dict) else {}
    return run


def _load_plan(run: dict[str, Any]) -> dict[str, Any]:
    try:
        plan = json.loads(run.get('test_plan_json') or '{}')
    except (ValueError, TypeError):
        return {}
    return plan if isinstance(plan, dict) else {}


def _load_result(run: dict[str, Any]) -> dict[str, Any]:
    try:
        result = json.loads(run.get('result_json') or '{}')
    except (ValueError, TypeError):
        return {}
    return result if isinstance(result, dict) else {}


def run_has_build_stage(run: dict[str, Any]) -> bool:
    plan = _load_plan(run)
    build = plan.get('build') if isinstance(plan.get('build'), dict) else {}
    return bool(run.get('jenkins_build_number') or run.get('jenkins_job') or has_build_config(build))


def _run_device_serials(run: dict[str, Any], plan: dict[str, Any] | None = None) -> list[str]:
    raw = run.get('devices_json') or '[]'
    try:
        parsed = json.loads(raw) if isinstance(raw, str) else raw
    except (ValueError, TypeError):
        return []
    if not isinstance(parsed, list):
        parsed = [parsed]
    worker_id = str(run.get('worker_id') or (plan or {}).get('worker_id') or '')
    prefix = f'{worker_id}:' if worker_id else ''
    serials: list[str] = []
    for item in parsed:
        text = item if isinstance(item, str) else (
            item.get('serial') or item.get('device_id') or item.get('serial_no') or ''
            if isinstance(item, dict) else ''
        )
        text = str(text or '').strip()
        if prefix and text.startswith(prefix):
            text = text[len(prefix):]
        if text:
            serials.append(text)
    return serials


def _sanitized_url(url: str) -> str:
    text = str(url or '').strip()
    if not text:
        return ''
    try:
        parsed = urlsplit(text)
        if parsed.username or parsed.password:
            host = parsed.hostname or ''
            netloc = f'{host}:{parsed.port}' if parsed.port else host
            return urlunsplit((parsed.scheme, netloc, parsed.path, parsed.query, ''))
    except ValueError:
        return ''
    return text


def _sanitize_environment(env: Any) -> dict[str, str]:
    if not isinstance(env, dict):
        return {}
    return {
        str(k): ('***' if is_sensitive_field(str(k)) else str(v or ''))
        for k, v in env.items() if k
    }


def _patch_summaries(build: dict[str, Any]) -> list[dict[str, str]]:
    raw = build.get('gerrit_patch')
    items = [raw] if isinstance(raw, dict) else raw if isinstance(raw, list) else []
    patches: list[dict[str, str]] = []
    for item in items:
        if not isinstance(item, dict):
            continue
        change_id = str(item.get('change_id') or '').strip()
        patchset = str(item.get('patchset') or '').strip()
        if change_id:
            patches.append({
                'change_id': change_id,
                'patchset': patchset,
                'repo_path': str(item.get('repo_path') or '').strip(),
            })
    return patches


def _preview_build_command(
    server_id: str, template_id: str, parameters: dict[str, Any],
) -> dict[str, Any] | None:
    if not server_id or not template_id:
        return None
    try:
        from features.build import get_build_service

        return get_build_service().preview_definition(server_id, template_id, parameters)
    except Exception:
        return None


def _build_dispatch_section(
    run: dict[str, Any],
    plan: dict[str, Any],
    build_job: dict[str, Any] | None,
) -> tuple[dict[str, Any] | None, dict[str, Any] | None]:
    if not run_has_build_stage(run):
        return None, None
    build = plan.get('build') if isinstance(plan.get('build'), dict) else {}
    params = build_parameters(build)
    server_id = str((build_job or {}).get('server_id') or build.get('server_id') or '')
    template_id = str((build_job or {}).get('template_id') or build.get('template_id') or '')
    job_params = (build_job or {}).get('parameters')
    if isinstance(job_params, dict) and job_params:
        params = {**params, **job_params}
    env = _sanitize_environment(params.get('environment'))
    workspace = str((build_job or {}).get('remote_workspace') or params.get('workspace') or '')
    lunch_target = str(params.get('lunch_target') or '')
    build_command_param = str(params.get('build_command') or '')
    clean_mode = str(params.get('clean_mode') or '')
    build_architecture = str(params.get('build_architecture') or '')
    vendor_workspace = str(params.get('vendor_workspace') or '')
    vendor_lunch_target = str(params.get('vendor_lunch_target') or '')
    grf_config = params.get('grf_config') if isinstance(params.get('grf_config'), dict) else {}
    sdk_source_id = str((build_job or {}).get('sdk_source_id') or build.get('sdk_source_id') or '')
    sdk_revision = str((build_job or {}).get('sdk_revision') or build.get('sdk_revision') or '')
    patches = _patch_summaries(build)
    has_patch = bool(patches or 'gerrit_patch' in build)
    gerrit_keep_patch = bool(build.get('gerrit_keep_patch', True)) if has_patch else None

    preview = None if (build_job and build_job.get('command')) else _preview_build_command(
        server_id, template_id, params,
    )
    rendered_command = str((build_job or {}).get('command') or (preview or {}).get('command') or '')
    if not workspace and preview:
        workspace = str(preview.get('workspace') or '')
    init_lines = [
        f'export {name}={shlex.quote(value)}'
        for name, value in env.items() if value and value != '***'
    ]
    from features.automation.build_inputs import effective_build_command

    effective_command_param = effective_build_command({
        'build_command': build_command_param,
        'clean_mode': clean_mode,
    })
    display_command = ' && '.join([*init_lines, rendered_command]) if (
        init_lines and rendered_command
    ) else (rendered_command or effective_command_param)
    summary = {
        'provider': str(build.get('provider') or ('ssh' if server_id else '')),
        'server_id': server_id,
        'template_id': template_id,
        'workspace': workspace,
        'lunch_target': lunch_target,
        'build_command': build_command_param,
        **({'clean_mode': clean_mode} if clean_mode else {}),
        **({'build_architecture': build_architecture} if build_architecture else {}),
        **({'vendor_workspace': vendor_workspace} if vendor_workspace else {}),
        **({'vendor_lunch_target': vendor_lunch_target} if vendor_lunch_target else {}),
        **({'grf_config': grf_config} if grf_config else {}),
        'environment': env,
        'sdk_source_id': sdk_source_id,
        'sdk_revision': sdk_revision,
        'patches': patches,
        **({'gerrit_keep_patch': gerrit_keep_patch} if gerrit_keep_patch is not None else {}),
    }
    detail_parts = []
    if build_architecture == 'grf_ssi':
        detail_parts.append('架构：GRF + SSI 双 SDK')
    if clean_mode == 'make_clean':
        detail_parts.append('编译方式：全量编译（make clean）')
    elif clean_mode == 'incremental':
        detail_parts.append('编译方式：增量编译')
    if workspace:
        detail_parts.append(f'{"System SDK" if build_architecture == "grf_ssi" else "工作目录"}：{workspace}')
    if vendor_workspace:
        detail_parts.append(f'Vendor SDK：{vendor_workspace}')
    if lunch_target:
        detail_parts.append(f'{"System Lunch" if build_architecture == "grf_ssi" else "Lunch"}：{lunch_target}')
    if vendor_lunch_target:
        detail_parts.append(f'Vendor Lunch：{vendor_lunch_target}')
    if gerrit_keep_patch is not None:
        detail_parts.append(f'补丁策略：{"保留在 SDK" if gerrit_keep_patch else "编译后移除"}')
    command_entry = {
        'stage': 'build',
        'label': '固件编译指令',
        'status': 'dispatched' if (build_job and build_job.get('command')) else 'planned',
        'command': display_command or (
            f'Jenkins Job: {run.get("jenkins_job")}' if run.get('jenkins_job') else ''
        ),
        'detail': ' · '.join(detail_parts),
    } if (display_command or run.get('jenkins_job')) else None
    return summary, command_entry


def _test_command_entry(
    run: dict[str, Any],
    plan: dict[str, Any],
    serials: list[str],
    cluster_job: dict[str, Any] | None,
) -> dict[str, Any]:
    test_mode = 'skip' if plan.get('test_mode') == 'skip' else ('retry' if plan.get('retry_dir') else 'normal')
    if test_mode == 'skip':
        return {
            'stage': 'test',
            'label': '测试执行指令',
            'status': 'skipped',
            'command': '',
            'detail': '已配置跳过测试（仅执行固件或设备准备阶段）',
        }
    req = (cluster_job or {}).get('request') if isinstance((cluster_job or {}).get('request'), dict) else {}
    argv = req.get('argv') if isinstance(req.get('argv'), list) and req.get('argv') else None
    spec = req.get('execution_spec') if isinstance(req.get('execution_spec'), dict) else None
    dispatched = bool(argv or spec or cluster_job)
    if not argv and spec:
        try:
            argv = build_argv_from_spec(spec)
        except ExecutionSpecError:
            argv = None
    note_parts: list[str] = []
    if not argv:
        test_type = str(run.get('test_type') or plan.get('test_type') or '').strip()
        suite_path = str(run.get('test_suite') or plan.get('test_suite') or '').strip()
        module = str(plan.get('test_module') or (plan.get('modules') or [''])[0] or '').strip()
        retry_dir = str(plan.get('retry_dir') or '').strip()
        test_case = str(plan.get('test_case') or '').strip()
        if not serials:
            note_parts.append('设备尚未锁定，<device> 为占位序列号')
        if not suite_path:
            note_parts.append('测试套件将在匹配可用套件后绑定')
        argv = build_preview_argv(
            test_type=test_type,
            suite_path=suite_path,
            module=module,
            test_case=test_case,
            retry_dir=retry_dir,
            include_filters=list(plan.get('include_filters') or []),
            devices=serials,
            local_server=str(plan.get('local_server') or ''),
            shard_count=int(plan.get('shard_count') or 0) if serials else 0,
            preparations=list(plan.get('preparations') or []),
        )
    return {
        'stage': 'test',
        'label': '测试执行指令',
        'status': 'dispatched' if dispatched else 'planned',
        'command': shlex.join(str(part) for part in argv),
        'detail': ' · '.join(note_parts),
    }


def _stage_retries_summary(plan: dict[str, Any]) -> dict[str, dict[str, int]]:
    raw = plan.get('stage_retries')
    if not isinstance(raw, dict):
        return {}
    result: dict[str, dict[str, int]] = {}
    for stage, policy in raw.items():
        if not isinstance(policy, dict):
            continue
        cleaned = {
            k: int(v)
            for k, v in policy.items()
            if k in ('max_attempts', 'delay_seconds') and isinstance(v, int) and not isinstance(v, bool)
        }
        if cleaned:
            result[str(stage)] = cleaned
    return result


def _resolve_aoa_profile_name(profile_ref: str) -> str:
    ref = str(profile_ref or '').strip()
    if not ref:
        return ''
    try:
        from features.devices import profile_store

        for item in profile_store().list_profiles('', include_all=True):
            if item.get('id') == ref or item.get('name') == ref:
                name = str(item.get('name') or '').strip()
                if name:
                    return name
    except Exception:
        pass
    return ref


def run_dispatch_overview(
    run: dict[str, Any],
    *,
    build_job: dict[str, Any] | None = None,
    cluster_job: dict[str, Any] | None = None,
) -> dict[str, Any]:
    """Build an allowlisted, credential-free execution plan and command preview."""
    plan = _load_plan(run)
    result_summary = _load_result(run)
    serials = _run_device_serials(run, plan)
    flash = plan.get('flash') if isinstance(plan.get('flash'), dict) else {}
    flash_mode = str(flash.get('mode') or 'skip')
    has_build = run_has_build_stage(run)
    artifact_path = str(run.get('artifact_path') or '').strip()
    artifact_url = _sanitized_url(str(run.get('artifact_url') or ''))
    share_id = str(flash.get('firmware_share_id') or '').strip()
    if has_build:
        firmware_source = 'auto_build'
        firmware_detail = artifact_path
    elif share_id:
        firmware_source = 'firmware_share'
        firmware_detail = share_id
    elif artifact_url:
        firmware_source = 'artifact_url'
        firmware_detail = artifact_url
    elif artifact_path:
        firmware_source = 'artifact_path'
        firmware_detail = artifact_path
    else:
        firmware_source = 'device_current'
        firmware_detail = ''

    selector_raw = plan.get('device_selector') if isinstance(plan.get('device_selector'), dict) else {}
    selector = {
        key: selector_raw[key]
        for key in ('min_count', 'product', 'variant', 'build_id', 'android_version', 'board', 'serial_prefix')
        if selector_raw.get(key) not in (None, '', 0)
    }
    raw_gsi = plan.get('gsi') if isinstance(plan.get('gsi'), dict) else None
    gsi = None
    if raw_gsi:
        gsi_recovery_ref = str(raw_gsi.get('recovery_profile') or '')
        gsi = {
            'system_path': str(raw_gsi.get('system_path') or ''),
            'vendor_path': str(raw_gsi.get('vendor_path') or ''),
            'vendor_from_build': bool(raw_gsi.get('vendor_from_build')),
            'gki': raw_gsi.get('gki', True) is not False,
            'system_fingerprint': str(raw_gsi.get('system_fingerprint') or ''),
            'recovery_profile': gsi_recovery_ref,
            'recovery_profile_name': _resolve_aoa_profile_name(gsi_recovery_ref),
        }
    raw_aoa = plan.get('aoa') if isinstance(plan.get('aoa'), dict) else {}
    aoa_profile_ref = str(raw_aoa.get('profile') or '')
    aoa = {
        'mode': str(raw_aoa.get('mode') or 'off'),
        'profile': aoa_profile_ref,
        'profile_name': _resolve_aoa_profile_name(aoa_profile_ref),
        'wait_adb_seconds': int(raw_aoa.get('wait_adb_seconds') or 0)
        if str(raw_aoa.get('wait_adb_seconds') or '').isdigit() else 0,
        'run_when_adb_online': bool(raw_aoa.get('run_when_adb_online')),
    }
    wifi = plan.get('wifi') if isinstance(plan.get('wifi'), dict) else {}
    wifi_ssid = str(wifi.get('ssid') or '')
    bootloader = str(plan.get('bootloader') or 'keep')
    prep_actions = [
        action for action in (plan.get('preparations') or [])
        if isinstance(action, str) and action in PREPARATION_TEMPLATES
    ]
    preparations = [
        {
            'action': action,
            'label': PREPARATION_TEMPLATES[action]['name'],
            'commands': [
                'adb ' + ' '.join(shlex.quote(arg) for arg in argv)
                for argv in PREPARATION_TEMPLATES[action]['commands']
            ],
        }
        for action in prep_actions
    ]
    build_summary, build_cmd = _build_dispatch_section(run, plan, build_job)
    commands: list[dict[str, Any]] = []
    if build_cmd:
        commands.append(build_cmd)
    if flash_mode != 'skip':
        commands.append({
            'stage': 'flash',
            'label': '完整固件烧写指令',
            'status': 'dispatched' if run.get('flash_command_id') else 'planned',
            'command': f'flash_firmware (wipe={str(bool(flash.get("wipe"))).lower()})'
            + (f' · {firmware_detail}' if firmware_detail else ''),
            'detail': f'命令 ID：{run.get("flash_command_id")}' if run.get('flash_command_id') else '',
        })
    if aoa['mode'] == 'user_build_recovery':
        aoa_cmds = (result_summary.get('aoa_receipt') or {}).get('commands') or []
        aoa_label = aoa['profile_name'] or aoa['profile'] or '-'
        commands.append({
            'stage': 'aoa',
            'label': 'AOA USB 调试恢复',
            'status': 'dispatched' if run.get('aoa_command_id') else 'planned',
            'command': '\n'.join(str(c) for c in aoa_cmds) if aoa_cmds else (
                f'aoa_recover profile={aoa_label} wait_adb={aoa["wait_adb_seconds"] or 60}s'
            ),
            'detail': f'命令 ID：{run.get("aoa_command_id")}' if run.get('aoa_command_id') else '',
        })
    if gsi:
        gsi_cmd_id = str((result_summary.get('gsi_receipt') or {}).get('command_id') or '')
        has_vendor_boot = bool(gsi['vendor_from_build'] or gsi['vendor_path'])
        gsi_parts = [
            'system=' + ('同构建产物' if not gsi['system_path'] else os.path.basename(gsi['system_path'])),
            'vendor=' + ('同构建产物' if gsi['vendor_from_build'] else (
                os.path.basename(gsi['vendor_path']) if gsi['vendor_path'] else '保持原状'
            )),
            *([f'gki={str(gsi["gki"]).lower()}'] if has_vendor_boot else []),
        ]
        commands.append({
            'stage': 'gsi',
            'label': 'GSI 分区烧写指令',
            'status': 'dispatched' if gsi_cmd_id else 'planned',
            'command': f'flash_gsi ({" · ".join(gsi_parts)})',
            'detail': f'命令 ID：{gsi_cmd_id}' if gsi_cmd_id else '',
        })
        if gsi['recovery_profile']:
            gsi_aoa_receipt = result_summary.get('gsi_recovery') or result_summary.get('gsi_aoa_receipt') or {}
            gsi_aoa_cmds = gsi_aoa_receipt.get('commands') or []
            gsi_aoa_cmd_id = str(gsi_aoa_receipt.get('command_id') or '')
            gsi_aoa_label = gsi['recovery_profile_name'] or gsi['recovery_profile']
            commands.append({
                'stage': 'gsi_aoa',
                'label': 'GSI 后 AOA 恢复',
                'status': 'dispatched' if gsi_aoa_cmd_id else 'planned',
                'command': '\n'.join(str(c) for c in gsi_aoa_cmds) if gsi_aoa_cmds else (
                    f'aoa_recover profile={gsi_aoa_label}'
                ),
                'detail': f'命令 ID：{gsi_aoa_cmd_id}' if gsi_aoa_cmd_id else '',
            })
    if bootloader != 'keep':
        bl_cmd_id = str((result_summary.get('bootloader_receipt') or {}).get('command_id') or '')
        commands.append({
            'stage': 'bootloader',
            'label': 'Bootloader 操作',
            'status': 'dispatched' if bl_cmd_id else 'planned',
            'command': f'fastboot flashing {bootloader}',
            'detail': f'命令 ID：{bl_cmd_id}' if bl_cmd_id else '',
        })
    test_mode = 'skip' if plan.get('test_mode') == 'skip' else ('retry' if plan.get('retry_dir') else 'normal')
    if preparations and test_mode != 'skip':
        commands.append({
            'stage': 'preparations',
            'label': '测试前设备准备指令',
            'status': 'dispatched' if cluster_job else 'planned',
            'command': '\n'.join(cmd for item in preparations for cmd in item['commands']),
            'detail': '、'.join(item['label'] for item in preparations),
        })
    commands.append(_test_command_entry(run, plan, serials, cluster_job))

    retry_policy_raw = plan.get('retry_policy') if isinstance(plan.get('retry_policy'), dict) else {}
    return redact_sensitive_data({
        'execution': {
            'worker_id': str(run.get('worker_id') or plan.get('worker_id') or ''),
            'devices': serials,
            'device_selector': selector,
            'firmware_source': firmware_source,
            'firmware_detail': firmware_detail,
            'flash_mode': flash_mode,
            'flash_wipe': bool(flash.get('wipe')),
            'has_build': has_build,
            'build': build_summary,
            'gsi': gsi,
            'bootloader': bootloader,
            'aoa': aoa,
            'wifi_ssid': wifi_ssid,
            'preparations': [{'action': p['action'], 'label': p['label']} for p in preparations],
            'stage_retries': _stage_retries_summary(plan),
        },
        'test': {
            'test_type': str(run.get('test_type') or plan.get('test_type') or ''),
            'test_mode': test_mode,
            'test_suite': str(run.get('test_suite') or plan.get('test_suite') or ''),
            'test_module': str(plan.get('test_module') or (plan.get('modules') or [''])[0] or ''),
            'test_case': str(plan.get('test_case') or ''),
            'retry_dir': str(plan.get('retry_dir') or ''),
            'shard_count': int(plan.get('shard_count') or 0) if str(plan.get('shard_count') or '').isdigit() else 0,
            'queue_timeout_seconds': int(plan.get('queue_timeout_seconds') or 0),
            'execution_timeout_seconds': int(plan.get('execution_timeout_seconds') or 0),
            'output_idle_timeout_seconds': int(plan.get('output_idle_timeout_seconds') or 0),
            'retry_policy': {
                'max_retries': int(retry_policy_raw.get('max_retries') or 0),
                'delay_seconds': int(retry_policy_raw.get('delay_seconds') or 60),
            },
        },
        'commands': commands,
    })


def run_configuration(run: dict[str, Any]) -> dict[str, str]:
    """Expose only display fields, never the full plan or its credentials."""
    plan = _load_plan(run)
    return {key: plan[key] for key in ('test_type', 'test_suite', 'test_module', 'retry_dir')
            if isinstance(plan.get(key), str)}
