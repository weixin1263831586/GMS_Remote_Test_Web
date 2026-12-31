"""Controlled read-only test preflight checklist with declarative environment advisories."""

from __future__ import annotations

import asyncio
import json
import shutil
from collections.abc import Callable
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from features.assistant.response import ToolResult
from features.assistant.run_actions import normalize_serial_list
from features.users import owner_id_from_request
from foundation.config.runtime_env import env_get
from foundation.ports.cluster import get_local_worker_id
from foundation.proc.processes import run_local_command
from foundation.task_runtime.execution_spec import SUITE_MODULE_EXTENSIONS


_SELECTED_DEVICE_PROPS = (
    "ro.build.type",
    "ro.debuggable",
    "ro.build.version.sdk",
    "ro.build.version.release",
    "ro.product.model",
)


@dataclass(frozen=True)
class EnvironmentAdvisoryRule:
    """Declarative reusable environment readiness rule evaluated during preflight."""

    rule_id: str
    evaluate: Callable[[dict[str, Any]], str | None]


def _advise_dfs_ap_frequency(ctx: dict[str, Any]) -> str | None:
    module_lower = str(ctx.get("test_module") or "").lower()
    if "betocq" not in module_lower:
        return None
    for d in ctx.get("device_checks") or ():
        ssid = str(d.get("wifi_ssid") or "").lower()
        freq = d.get("wifi_freq_mhz")
        if ("dfs" in ssid or "betocq" in ssid) and isinstance(freq, int) and not (5260 <= freq <= 5720):
            return (
                f"设备 {d['serial']} 连接的 AP `{d.get('wifi_ssid')}` 当前频点为 {freq} MHz，"
                "超出 BeToCQ DFS 用例建议的 5260–5720 MHz 区间，存在 WRONG_AP_FREQUENCY 风险"
            )
        for scanned in d.get("wifi_scanned_aps") or ():
            if not isinstance(scanned, dict):
                continue
            ap_ssid = str(scanned.get("ssid") or "")
            ap_freq = scanned.get("freq_mhz")
            if "dfs" in ap_ssid.lower() and isinstance(ap_freq, int) and not (5260 <= ap_freq <= 5720):
                return (
                    f"设备 {d['serial']} 扫描到的 DFS AP `{ap_ssid}` 当前频点为 {ap_freq} MHz，"
                    "超出 BeToCQ DFS 用例建议的 5260–5720 MHz 区间，存在 WRONG_AP_FREQUENCY 风险"
                )
    return None


def _advise_root_or_userdebug(ctx: dict[str, Any]) -> str | None:
    module_lower = str(ctx.get("test_module") or "").lower()
    test_type_lower = str(ctx.get("test_type") or "").lower()
    if "betocq" not in module_lower and "gts-root" not in test_type_lower:
        return None
    checks = list(ctx.get("device_checks") or ())
    non_debug = [
        d for d in checks
        if d.get("build_type") == "user"
        and str(d.get("debuggable") or "") != "1"
        and str(d.get("adbd_uid") or "") != "0"
    ]
    if non_debug:
        serials = ", ".join(d["serial"] for d in non_debug)
        debuggable = str(non_debug[0].get("debuggable") or "0")
        return (
            f"设备 {serials} 当前为 user 构建（ro.debuggable={debuggable}）；"
            "BeToCQ/gts-root 需要 adb root（uid=0），否则易触发 UnrootedDeviceError，"
            "建议刷入 userdebug（调测）或 user + vendor_boot-debug.img（保留 user/release-keys 认证指纹）"
        )
    unverified_user_root = [
        d for d in checks
        if d.get("build_type") == "user"
        and str(d.get("debuggable") or "") == "1"
        and str(d.get("adbd_uid") or "") not in {"", "0"}
        and str(d.get("adb_root") or "") != "1"
    ]
    if unverified_user_root:
        serials = ", ".join(d["serial"] for d in unverified_user_root)
        return (
            f"设备 {serials} 为 user 构建（ro.debuggable=1，但当前 adbd uid={unverified_user_root[0].get('adbd_uid')} 未处于 root）；"
            "请确认设备已刷入 vendor_boot-debug.img 且可执行 adb root → uid=0，避免跑测触发 UnrootedDeviceError"
        )
    return None


def _advise_betocq_python_runtime(ctx: dict[str, Any]) -> str | None:
    module_lower = str(ctx.get("test_module") or "").lower()
    if "betocq" not in module_lower:
        return None
    hr = ctx.get("host_runtime") or {}
    default_py = str(hr.get("python3_version") or "")
    betocq_py = str(hr.get("betocq_python_version") or "")
    if default_py and "3.10." in default_py and not hr.get("betocq_python_available"):
        return f"目标 Worker 默认 {default_py} 且未检测到 betocq Python 3.12+，Mobly/BeToCQ 用例可能无法启动"
    if betocq_py and not betocq_py.startswith("Python 3.12") and "3.10." in default_py:
        return f"目标 Worker betocq Python 版本为 {betocq_py}，请确认 Worker 服务 PATH 已前置 Python 3.12+"
    return None


_ENVIRONMENT_ADVISORIES: tuple[EnvironmentAdvisoryRule, ...] = (
    EnvironmentAdvisoryRule("betocq_dfs_ap_frequency", _advise_dfs_ap_frequency),
    EnvironmentAdvisoryRule("betocq_userdebug_build", _advise_root_or_userdebug),
    EnvironmentAdvisoryRule("betocq_python_runtime", _advise_betocq_python_runtime),
)


def evaluate_environment_advisories(
    *,
    test_type: str,
    test_module: str,
    device_checks: list[dict[str, Any]],
    host_runtime: dict[str, Any],
) -> list[dict[str, str]]:
    """Evaluate all declarative environment rules and return structured advisories."""
    ctx = {
        "test_type": test_type,
        "test_module": test_module,
        "device_checks": device_checks,
        "host_runtime": host_runtime,
    }
    advisories: list[dict[str, str]] = []
    for rule in _ENVIRONMENT_ADVISORIES:
        message = rule.evaluate(ctx)
        if message:
            advisories.append({"rule_id": rule.rule_id, "message": message})
    return advisories


def _probe_local_host_runtime() -> dict[str, Any]:
    """Lightweight fallback host runtime probe when local_worker port is unwired (unit tests)."""
    info: dict[str, Any] = {}
    python_bin = shutil.which("python3") or ""
    if python_bin:
        info["python3_path"] = python_bin
        try:
            proc = run_local_command([python_bin, "--version"], timeout=3)
            info["python3_version"] = (proc.stdout or proc.stderr or "").strip() or "unknown"
        except Exception:
            info["python3_version"] = "unknown"
    key_path_raw = env_get("APE_API_KEY", "").strip()
    if key_path_raw:
        key_path = Path(key_path_raw)
        if key_path.is_file():
            try:
                parsed = json.loads(key_path.read_text(encoding="utf-8"))
                valid_schema = (
                    isinstance(parsed, dict)
                    and parsed.get("type") == "service_account"
                    and bool(parsed.get("private_key_id"))
                    and bool(parsed.get("client_email"))
                )
                info["ape_api_key"] = {
                    "present": True,
                    "filename": key_path.name,
                    "status": "valid_json" if valid_schema else "invalid_schema",
                }
            except Exception:
                info["ape_api_key"] = {"present": True, "filename": key_path.name, "status": "unreadable_or_invalid_json"}
        else:
            info["ape_api_key"] = {"present": False, "filename": key_path.name, "status": "file_not_found"}
    return info


def _extract_selected_props(raw_data: Any) -> dict[str, str]:
    """Extract only whitelisted non-secret Android build properties from device_config_props."""
    props_map: dict[str, str] = {}
    if isinstance(raw_data, dict):
        items = raw_data.get("props") or raw_data.get("items") or raw_data.get("data") or raw_data
        if isinstance(items, dict):
            for key in _SELECTED_DEVICE_PROPS:
                if key in items and items[key] is not None:
                    props_map[key] = str(items[key]).strip()[:120]
        elif isinstance(items, list):
            wanted = set(_SELECTED_DEVICE_PROPS)
            for row in items:
                if isinstance(row, dict):
                    k = str(row.get("key") or row.get("name") or "").strip()
                    if k in wanted:
                        props_map[k] = str(row.get("value") or "").strip()[:120]
    return props_map


def _scan_local_testcases_dir(testcases_dir: Path, test_module: str) -> tuple[list[str], list[str]]:
    exact_hits: list[str] = []
    near_hits: list[str] = []
    if not testcases_dir.is_dir():
        return exact_hits, near_hits
    target_lower = test_module.lower()
    suite_label = testcases_dir.parent.parent.name or testcases_dir.parent.name
    for entry in sorted(testcases_dir.iterdir(), key=lambda p: p.name.lower()):
        name = entry.name
        lower = name.lower()
        stem = name
        for ext in SUITE_MODULE_EXTENSIONS:
            if lower.endswith(ext):
                stem = name[:-len(ext)]
                break
        if stem.lower() == target_lower:
            label = f"{suite_label}:{stem}"
            if label not in exact_hits:
                exact_hits.append(label)
        elif target_lower in stem.lower() and stem not in near_hits and len(near_hits) < 5:
            near_hits.append(stem)
    return exact_hits, near_hits


async def run_test_preflight_check(
    executor_instance: Any,
    session: dict[str, Any],
    request: Any,
    params: dict[str, Any],
) -> ToolResult:
    """Aggregate read-only device, suite/module, and Worker readiness checks in one turn."""
    serials = normalize_serial_list(params.get("device_serials") or params.get("devices"))
    test_type = str(params.get("test_type") or "").strip()
    test_module = str(params.get("test_module") or "").strip()
    requested_worker = str(params.get("worker_id") or "").strip()

    loaded = await executor_instance._load_device_summaries(request)
    if isinstance(loaded, ToolResult):
        return loaded

    by_serial = {str(item.get("serial_no") or item.get("device_id") or ""): item for item in loaded}
    target_rows: list[dict[str, Any]] = []
    missing_serials: list[str] = []
    if serials:
        for serial in serials:
            row = by_serial.get(serial) or next(
                (item for item in loaded if str(item.get("device_id") or "").endswith(f":{serial}")),
                None,
            )
            if row:
                target_rows.append(row)
            else:
                missing_serials.append(serial)
    else:
        target_rows = loaded[:6]

    blockers: list[str] = []
    warnings: list[str] = []
    for serial in missing_serials:
        blockers.append(f"设备 {serial} 未在当前账号可见库存中找到")

    resolved_workers = {
        str(row.get("worker_id") or "").strip()
        for row in target_rows
        if str(row.get("worker_id") or "").strip()
    }
    if len(resolved_workers) > 1 and not requested_worker:
        blockers.append(f"所选设备分布在不同 Worker（{', '.join(sorted(resolved_workers))}），不能合并为单次测试任务")
    worker_id = requested_worker or (next(iter(resolved_workers)) if resolved_workers else "")
    if not worker_id:
        worker_id = str((session.get("workspace_context") or {}).get("worker_id") or "").strip()

    owner_id = owner_id_from_request(request) or str(session.get("owner_id") or "")
    adb_ready_serials = [
        str(row.get("serial_no") or row.get("device_id") or "")
        for row in target_rows
        if str(row.get("status") or "").lower() in {"online", "device"}
        and str(row.get("protocol") or "").lower() == "adb"
    ][:4]

    suite_info: dict[str, Any] = {"test_type": test_type, "test_module": test_module}
    matched_tools_path = ""
    if test_type:
        from features.assistant.workflow_execution import workflow_preflight_lookups

        lookups = workflow_preflight_lookups(
            {**(session.get("workspace_context") or {}), **({"worker_id": worker_id} if worker_id else {})},
            owner_id,
        )
        matched = await asyncio.to_thread(lookups["suite_lookup"], test_type, worker_id)
        suite_info["suite_lookup"] = matched
        if matched.get("ok"):
            matched_tools_path = str(matched.get("tools_path") or "").strip()
        else:
            blockers.append(str(matched.get("reason") or f"未找到 {test_type} 测试套件"))

    worker_probe: dict[str, Any] = {}
    if worker_id:
        try:
            from features.cluster import run_host_preflight

            worker_probe = await run_host_preflight(
                worker_id,
                {"tools_path": matched_tools_path, "test_module": test_module, "device_serials": adb_ready_serials},
                actor_id=owner_id,
                timeout=12,
            )
            if not isinstance(worker_probe, dict):
                worker_probe = {}
        except Exception:
            worker_probe = {}

    probe_devices_map: dict[str, dict[str, Any]] = (
        worker_probe.get("devices") if isinstance(worker_probe.get("devices"), dict) else {}
    )
    missing_prop_serials = [
        serial for serial in adb_ready_serials
        if not (isinstance(probe_devices_map.get(serial), dict) and probe_devices_map[serial].get("probe_ok"))
    ]

    async def _fetch_props(serial: str) -> tuple[str, dict[str, str]]:
        try:
            res = await executor_instance.execute(
                session, request, "device_config_props", {"device_id": serial}
            )
            if res.success:
                return serial, _extract_selected_props(res.data)
        except Exception:
            pass
        return serial, {}

    async def _verify_module_fallback() -> None:
        if not test_module:
            return
        probe_mod = worker_probe.get("suite_module") if isinstance(worker_probe.get("suite_module"), dict) else {}
        if probe_mod.get("checked"):
            exact_hits = list(probe_mod.get("exact_matches") or [])
            near_hits = list(probe_mod.get("near_matches") or [])
            suite_info["module_search_source"] = f"worker:{worker_id}"
            suite_info["exact_module_matches"] = exact_hits
            if not exact_hits:
                hint = f"（相近候选：{', '.join(near_hits)}）" if near_hits else ""
                warnings.append(f"目标套件中未精确匹配模块 {test_module}{hint}")
            return

        exact_hits, near_hits = [], []
        if matched_tools_path and worker_id == get_local_worker_id():
            suite_root = Path(matched_tools_path).parent if matched_tools_path.endswith("/tools") else Path(matched_tools_path)
            testcases_dir = suite_root / "testcases"
            if testcases_dir.is_dir():
                exact_hits, near_hits = _scan_local_testcases_dir(testcases_dir, test_module)
                suite_info["module_search_source"] = str(testcases_dir)
        if not exact_hits:
            mod_params: dict[str, Any] = {"query": test_module}
            if test_type:
                base_type = test_type.lower().split("-", 1)[0]
                if base_type in {"cts", "vts", "gts", "sts"}:
                    mod_params["suite_types"] = base_type
            mod_res = await executor_instance._query_suite_modules(session, request, mod_params)
            suite_info["module_search_ok"] = mod_res.success
            if mod_res.success and isinstance(mod_res.data, dict):
                for mod in mod_res.data.get("modules") or ():
                    if not isinstance(mod, dict):
                        continue
                    name = str(mod.get("module") or mod.get("name") or "").strip()
                    suite_ver = str(mod.get("suite_version") or mod.get("suite_type") or "").strip()
                    if name.lower() == test_module.lower():
                        label = f"{suite_ver}:{name}" if suite_ver else name
                        if label not in exact_hits:
                            exact_hits.append(label)
                    elif name and name not in near_hits and len(near_hits) < 5:
                        near_hits.append(name)
                suites_data = mod_res.data.get("suites")
                if isinstance(suites_data, dict):
                    for suite_key, entry in suites_data.items():
                        for mod in ((entry.get("modules") or ()) if isinstance(entry, dict) else ()):
                            name = str(mod.get("name") if isinstance(mod, dict) else mod).strip()
                            if name.lower() == test_module.lower():
                                label = f"{suite_key}:{name}"
                                if label not in exact_hits:
                                    exact_hits.append(label)
                            elif name and name not in near_hits and len(near_hits) < 5:
                                near_hits.append(name)
        suite_info["exact_module_matches"] = exact_hits
        if not exact_hits:
            hint = f"（相近候选：{', '.join(near_hits)}）" if near_hits else ""
            warnings.append(f"目标套件中未精确匹配模块 {test_module}{hint}")

    prop_tasks = [_fetch_props(serial) for serial in missing_prop_serials]
    gathered_props, _ = await asyncio.gather(
        asyncio.gather(*prop_tasks) if prop_tasks else asyncio.sleep(0, result=[]),
        _verify_module_fallback(),
    )
    props_by_serial = dict(gathered_props)

    device_checks: list[dict[str, Any]] = []
    sleeping_serials: list[str] = []
    for row in target_rows:
        serial = str(row.get("serial_no") or row.get("device_id") or "")
        status = str(row.get("status") or "unknown").lower()
        protocol = str(row.get("protocol") or "unknown").lower()
        locked = bool(row.get("locked"))
        stale = bool(row.get("stale"))
        available = not locked and not stale and status in {"online", "device"} and protocol == "adb"
        if locked:
            blockers.append(f"设备 {serial} 当前被占用（{row.get('locked_by') or 'other'}）")
        elif stale or not available:
            blockers.append(f"设备 {serial} 当前不可直接跑 ADB 测试（status={status}, protocol={protocol}）")
        props = props_by_serial.get(serial) or {}
        dprobe = probe_devices_map.get(serial) if isinstance(probe_devices_map.get(serial), dict) and probe_devices_map[serial].get("probe_ok") else {}
        wakefulness = str(dprobe.get("wakefulness") or "")
        wifi_ssid = str(dprobe.get("wifi_ssid") or "")
        wifi_freq = dprobe.get("wifi_freq_mhz")
        battery_level = dprobe.get("battery_level")
        storage_free_gb = dprobe.get("storage_free_gb")

        if wakefulness.lower() in {"dozing", "asleep"}:
            sleeping_serials.append(serial)
        if isinstance(battery_level, int) and battery_level < 20 and not dprobe.get("battery_powered"):
            warnings.append(f"设备 {serial} 电量较低（{battery_level}% 且未充电）")
        if isinstance(storage_free_gb, (int, float)) and storage_free_gb < 2.0:
            warnings.append(f"设备 {serial} /data 剩余存储仅 {storage_free_gb:.2f} GB")

        device_checks.append({
            "serial": serial,
            "worker_id": str(row.get("worker_id") or ""),
            "status": status,
            "protocol": protocol,
            "available": available,
            "locked": locked,
            "model": str(dprobe.get("model") or row.get("model") or props.get("ro.product.model") or ""),
            "android_version": str(dprobe.get("android_version") or row.get("android_version") or props.get("ro.build.version.release") or ""),
            "sdk": str(dprobe.get("sdk") or props.get("ro.build.version.sdk") or ""),
            "build_type": str(dprobe.get("build_type") or props.get("ro.build.type") or ""),
            "debuggable": str(dprobe.get("debuggable") or props.get("ro.debuggable") or ""),
            "adbd_uid": str(dprobe.get("adbd_uid") or ""),
            "adb_root": str(dprobe.get("adb_root") or ""),
            "fingerprint": str(dprobe.get("fingerprint") or ""),
            "vbmeta_state": str(dprobe.get("vbmeta_state") or ""),
            "wakefulness": wakefulness,
            "wifi_ssid": wifi_ssid,
            "wifi_freq_mhz": wifi_freq,
            "wifi_scanned_aps": list(dprobe.get("wifi_scanned_aps") or []),
            "battery_level": battery_level,
            "storage_free_gb": storage_free_gb,
        })

    remediation_actions: list[dict[str, Any]] = []
    if sleeping_serials:
        warnings.append(
            f"设备 {', '.join(sleeping_serials)} 当前屏幕处于休眠/Dozing 状态，可先执行 device_prepare_screen 唤醒并设置常亮"
        )
        remediation_actions.append({
            "label": "一键唤醒并设置常亮",
            "action": "device_prepare_screen",
            "params": {"device_serials": sleeping_serials},
        })

    worker_info: dict[str, Any] = {"worker_id": worker_id}
    host_runtime: dict[str, Any] = {}
    if worker_id:
        try:
            from features.cluster import get_worker_snapshot

            worker_rec = await asyncio.to_thread(get_worker_snapshot, worker_id)
            if worker_rec:
                worker_info.update({
                    "status": worker_rec.get("status"),
                    "disk_free_gb": worker_rec.get("disk_free_gb"),
                    "disk_percent": worker_rec.get("disk_percent"),
                    "running_jobs": worker_rec.get("running_jobs"),
                })
                if str(worker_rec.get("status") or "") == "offline":
                    blockers.append(f"目标 Worker {worker_id} 当前离线")
        except Exception:
            pass
        host_runtime = (
            worker_probe.get("host_runtime")
            if isinstance(worker_probe.get("host_runtime"), dict) and worker_probe.get("host_runtime")
            else (await asyncio.to_thread(_probe_local_host_runtime) if worker_id == get_local_worker_id() else {})
        )
        if host_runtime:
            worker_info["host_runtime"] = host_runtime
            if worker_info.get("disk_free_gb") is None and host_runtime.get("disk_free_gb") is not None:
                worker_info["disk_free_gb"] = host_runtime["disk_free_gb"]
            if test_type.lower().startswith("gts"):
                key_state = (host_runtime.get("ape_api_key") or {}).get("status")
                if key_state != "valid_json":
                    warnings.append(f"目标 Worker GTS 密钥 APE_API_KEY 状态异常（{key_state or 'missing'}）")
        disk_free = worker_info.get("disk_free_gb")
        if isinstance(disk_free, (int, float)) and disk_free > 0 and disk_free < 10:
            warnings.append(f"Worker {worker_id} 剩余磁盘仅 {disk_free:.1f} GB，可能影响大套件日志/报告写入")

    advisories = evaluate_environment_advisories(
        test_type=test_type,
        test_module=test_module,
        device_checks=device_checks,
        host_runtime=host_runtime,
    )
    for adv in advisories:
        warnings.append(adv["message"])

    lines = ["### 测试前置体检结果"]
    if device_checks:
        has_telemetry = any(
            d.get("wakefulness") or d.get("wifi_ssid") or d.get("battery_level") is not None
            for d in device_checks
        )
        if has_telemetry:
            lines.append("| 设备 | 状态/协议 | 屏幕 | Wi-Fi | 电量/存储 | 构建/SDK | Worker |")
            lines.append("| :--- | :--- | :--- | :--- | :--- | :--- | :--- |")
            for d in device_checks:
                build_sdk = " / ".join(p for p in (d["build_type"], f"SDK {d['sdk']}" if d["sdk"] else "", f"Android {d['android_version']}" if d["android_version"] else "") if p) or "-"
                wake = "✅ Awake" if d["wakefulness"] == "Awake" else (f"⚠️ {d['wakefulness']}" if str(d["wakefulness"]).lower() in {"dozing", "asleep"} else (d["wakefulness"] or "-"))
                wifi_str = f"{d['wifi_ssid']} ({d['wifi_freq_mhz']}MHz)" if d["wifi_ssid"] and d.get("wifi_freq_mhz") else (d["wifi_ssid"] or "-")
                bat_str = f"{d['battery_level']}%" if d.get("battery_level") is not None else "-"
                sto_str = f"{d['storage_free_gb']}GB" if d.get("storage_free_gb") is not None else "-"
                lines.append(
                    f"| {d['serial']} | {d['status']}/{d['protocol']} {'✅' if d['available'] else '❌'} | "
                    f"{wake} | {wifi_str} | {bat_str} / {sto_str} | {build_sdk} | {d['worker_id'] or '-'} |"
                )
        else:
            lines.append("| 设备 | 状态/协议 | 可用 | 构建/SDK | Worker |")
            lines.append("| :--- | :--- | :--- | :--- | :--- |")
            for d in device_checks:
                build_sdk = " / ".join(p for p in (d["build_type"], f"SDK {d['sdk']}" if d["sdk"] else "", f"Android {d['android_version']}" if d["android_version"] else "") if p) or "-"
                lines.append(f"| {d['serial']} | {d['status']} / {d['protocol']} | {'✅' if d['available'] else '❌'} | {build_sdk} | {d['worker_id'] or '-'} |")
    if worker_id:
        hr = worker_info.get("host_runtime") or {}
        py_parts = [p for p in (hr.get("python3_version"), f"betocq: {hr['betocq_python_version']}" if hr.get("betocq_python_version") else "") if p]
        py_text = " / ".join(py_parts) or "-"
        key_meta = hr.get("ape_api_key") or {}
        key_text = f"{key_meta.get('filename', '-')} ({key_meta.get('status', '-')})" if key_meta else "-"
        disk_text = f"{worker_info.get('disk_free_gb')} GB" if worker_info.get("disk_free_gb") is not None else "-"
        lines.append(
            f"- **Worker `{worker_id}`**：状态 `{worker_info.get('status') or 'unknown'}`"
            f" · 运行中任务 `{worker_info.get('running_jobs', 0)}`"
            f" · 可用磁盘 `{disk_text}`"
            + (f" · Python `{py_text}` · APE_API_KEY `{key_text}`" if hr else "")
        )
    if suite_info.get("suite_lookup"):
        sl = suite_info["suite_lookup"]
        lines.append(f"- **套件匹配**：{'✅ ' + str(sl.get('detail') or sl.get('suite_path') or '') if sl.get('ok') else '❌ ' + str(sl.get('reason') or '')}")
    if test_module:
        exact = suite_info.get("exact_module_matches") or []
        lines.append(f"- **模块校验 `{test_module}`**：{'✅ 命中 ' + ', '.join(exact) if exact else '⚠️ 未在目标套件中精确命中'}")
    if blockers:
        lines.append("- **阻塞项**：" + "；".join(blockers))
    if warnings:
        lines.append("- **风险提示**：" + "；".join(warnings))
    if not blockers and not warnings:
        lines.append("- **结论**：前置体检全部通过，可直接生成工作流计划。")

    return ToolResult(
        success=True,
        tool_name="test_preflight_check",
        data={
            "ready": not blockers,
            "worker": worker_info,
            "devices": device_checks,
            "suite": suite_info,
            "blockers": blockers,
            "warnings": warnings,
            "advisories": advisories,
        },
        formatted_text="\n".join(lines),
        kind="detail",
        page="automation",
        quick_actions=remediation_actions,
    )
