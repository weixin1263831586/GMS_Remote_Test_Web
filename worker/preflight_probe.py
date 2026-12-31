"""Read-only Worker host, suite-module, and device preflight probe.

Executed identically on local and remote Workers via the typed ``host_preflight``
command. Never reads or returns secret material (e.g. private keys) and never
interpolates untrusted values into shell commands.
"""

from __future__ import annotations

import json
import re
import shutil
from pathlib import Path
from typing import Any

from foundation.config.runtime_env import env_get
from foundation.proc.processes import run_local_command
from foundation.task_runtime.execution_spec import SUITE_MODULE_EXTENSIONS

from .device_actions import probe_devices


_SAFE_SERIAL_RE = re.compile(r"^[A-Za-z0-9._:@-]{1,128}$")

# Single fixed read-only device telemetry script (zero untrusted interpolation).
_DEVICE_PREFLIGHT_SHELL = (
    "echo GMS_BUILD_TYPE=$(getprop ro.build.type 2>/dev/null); "
    "echo GMS_DEBUGGABLE=$(getprop ro.debuggable 2>/dev/null); "
    "echo GMS_SDK=$(getprop ro.build.version.sdk 2>/dev/null); "
    "echo GMS_RELEASE=$(getprop ro.build.version.release 2>/dev/null); "
    "echo GMS_MODEL=$(getprop ro.product.model 2>/dev/null); "
    "echo GMS_ADBD_UID=$(id -u 2>/dev/null); "
    "echo GMS_ADB_ROOT=$(getprop service.adb.root 2>/dev/null); "
    "echo GMS_FINGERPRINT=$(getprop ro.build.fingerprint 2>/dev/null); "
    "echo GMS_VBMETA_STATE=$(getprop ro.boot.vbmeta.device_state 2>/dev/null); "
    "pw=$(dumpsys power 2>/dev/null | grep -m1 -E 'mWakefulness=|Display Power: state=|mScreenState='); "
    "echo GMS_POWER=$pw; "
    "bat=$(dumpsys battery 2>/dev/null | grep -E 'level:|AC powered:|USB powered:' | tr '\\n' ' '); "
    "echo GMS_BATTERY=$bat; "
    "dfline=$(df -k /data 2>/dev/null | tail -1); "
    "echo GMS_DF_DATA=$dfline; "
    "wf=$(cmd wifi status 2>/dev/null | grep -E 'Wifi is |SSID:|Frequency:|RSSI:' | head -n 6 | tr '\\n' ' '); "
    "if [ -z \"$wf\" ]; then "
    "  wf=$(dumpsys wifi 2>/dev/null | grep -m1 'mWifiInfo ' | head -c 260); "
    "fi; "
    "echo GMS_WIFI=$wf; "
    "scan=$(cmd wifi list-scan-results 2>/dev/null | grep -iE 'betocq|dfs' | head -n 6 | tr '\\n' '|'); "
    "echo GMS_WIFI_SCAN=$scan"
)


def _probe_host_runtime(data_root: Path | None = None) -> dict[str, Any]:
    """Collect safe, non-secret Python / APE_API_KEY / disk readiness metadata."""
    info: dict[str, Any] = {}
    python_bin = shutil.which("python3") or ""
    if python_bin:
        info["python3_path"] = python_bin
        try:
            proc = run_local_command([python_bin, "--version"], timeout=3)
            info["python3_version"] = (proc.stdout or proc.stderr or "").strip() or "unknown"
        except Exception:
            info["python3_version"] = "unknown"

    betocq_py = Path.home() / "GMS-Suite" / "betocq" / "python" / "bin" / "python3"
    if betocq_py.exists():
        info["betocq_python_available"] = True
        try:
            proc = run_local_command([str(betocq_py), "--version"], timeout=3)
            ver = (proc.stdout or proc.stderr or "").strip()
            if ver:
                info["betocq_python_version"] = ver
        except Exception:
            pass

    key_path_raw = env_get("APE_API_KEY", "").strip()
    if not key_path_raw:
        default_root = env_get("GMS_SOFTWARE_ROOT", "").strip() or str(Path.home() / "Software")
        candidate = Path(default_root) / "gts-rockchip.json"
        if candidate.is_file():
            key_path_raw = str(candidate)
    if not key_path_raw:
        info["ape_api_key"] = {"present": False, "status": "missing"}
    else:
        key_path = Path(key_path_raw)
        if not key_path.is_file():
            info["ape_api_key"] = {"present": False, "filename": key_path.name, "status": "file_not_found"}
        else:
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
                    "key_id_prefix": str(parsed.get("private_key_id") or "")[:8] if valid_schema else "",
                }
            except Exception:
                info["ape_api_key"] = {
                    "present": True,
                    "filename": key_path.name,
                    "status": "unreadable_or_invalid_json",
                }

    try:
        disk_target = Path(data_root).expanduser() if data_root else Path.home()
        if not disk_target.exists():
            disk_target = Path.home()
        usage = shutil.disk_usage(disk_target)
        info["disk_free_gb"] = round(usage.free / (1024 ** 3), 2)
        info["disk_total_gb"] = round(usage.total / (1024 ** 3), 2)
    except OSError:
        pass
    return info


def _resolved_within_roots(candidate: Path, allowed_roots: list[Path]) -> bool:
    resolved = candidate.expanduser().resolve()
    for root in allowed_roots:
        try:
            bound = Path(root).expanduser().resolve()
        except OSError:
            continue
        if resolved == bound or bound in resolved.parents:
            return True
    return False


def _probe_suite_module(
    suite_roots: list[Path],
    tools_path: str,
    test_module: str,
) -> dict[str, Any]:
    """Check whether ``test_module`` exists in ``<suite_root>/testcases/`` within allowed roots."""
    result: dict[str, Any] = {
        "checked": False,
        "tools_path": tools_path,
        "test_module": test_module,
        "exact_matches": [],
        "near_matches": [],
    }
    if not tools_path or not test_module:
        return result
    try:
        tools = Path(tools_path).expanduser().resolve()
    except OSError:
        return result
    if suite_roots and not _resolved_within_roots(tools, suite_roots):
        result["error"] = "suite tools_path is outside Worker suite roots"
        return result
    suite_root = tools.parent if tools.name == "tools" else tools
    testcases_dir = suite_root / "testcases"
    if not testcases_dir.is_dir():
        result["error"] = "testcases directory not found"
        return result

    result["checked"] = True
    target_lower = test_module.lower()
    exact_matches: list[str] = []
    near_matches: list[str] = []
    suite_label = suite_root.parent.name or suite_root.name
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
            if label not in exact_matches:
                exact_matches.append(label)
        elif target_lower in stem.lower() and stem not in near_matches and len(near_matches) < 5:
            near_matches.append(stem)
    result["exact_matches"] = exact_matches
    result["near_matches"] = near_matches
    return result


def parse_device_preflight_output(serial: str, output: str) -> dict[str, Any]:
    """Parse structured key=value lines emitted by ``_DEVICE_PREFLIGHT_SHELL``."""
    kv: dict[str, str] = {}
    for line in output.splitlines():
        if "=" in line and line.startswith("GMS_"):
            key, val = line.split("=", 1)
            kv[key.strip()] = val.strip()

    power_raw = kv.get("GMS_POWER", "")
    wakefulness = "unknown"
    wake_match = re.search(r"mWakefulness=([A-Za-z]+)", power_raw)
    if wake_match:
        wakefulness = wake_match.group(1)
    elif "state=ON" in power_raw or "mScreenState=ON" in power_raw:
        wakefulness = "Awake"
    elif "state=OFF" in power_raw or "mScreenState=OFF" in power_raw:
        wakefulness = "Asleep"

    battery_raw = kv.get("GMS_BATTERY", "")
    battery_level: int | None = None
    lvl_match = re.search(r"level:\s*(\d+)", battery_raw)
    if lvl_match:
        battery_level = int(lvl_match.group(1))
    powered = bool(re.search(r"(?:AC|USB)\s+powered:\s*true", battery_raw, re.IGNORECASE))

    storage_free_gb: float | None = None
    df_parts = kv.get("GMS_DF_DATA", "").split()
    if len(df_parts) >= 4 and df_parts[3].isdigit():
        storage_free_gb = round(int(df_parts[3]) / (1024 * 1024), 2)

    wifi_raw = kv.get("GMS_WIFI", "")
    wifi_ssid = ""
    ssid_match = re.search(r'SSID:\s*"?([^",]+)"?', wifi_raw)
    if ssid_match:
        cand = ssid_match.group(1).strip()
        if cand and cand.lower() not in {"<unknown ssid>", "none"}:
            wifi_ssid = cand[:64]
    wifi_freq_mhz: int | None = None
    freq_match = re.search(r"Frequency:\s*(\d+)\s*MHz", wifi_raw, re.IGNORECASE)
    if freq_match:
        wifi_freq_mhz = int(freq_match.group(1))

    wifi_scanned_aps: list[dict[str, Any]] = []
    seen_aps: set[tuple[str, int]] = set()
    for entry in (kv.get("GMS_WIFI_SCAN") or "").split("|"):
        cleaned_entry = entry.strip()
        if not cleaned_entry:
            continue
        # Typical `cmd wifi list-scan-results` row:
        #   aa:bb:cc:dd:ee:ff   5805   -48   1.2   betocq-5g-dfs-ap   [WPA2-PSK...]
        match = re.search(
            r"\b(\d{4})\s+-?\d+\s+\S+\s+([^\[\s][^\[|]{0,63}?)(?:\s+\[|$)",
            cleaned_entry,
        )
        if not match:
            continue
        freq_val = int(match.group(1))
        ap_ssid = match.group(2).strip()[:64]
        key = (ap_ssid, freq_val)
        if ap_ssid and key not in seen_aps:
            seen_aps.add(key)
            wifi_scanned_aps.append({"ssid": ap_ssid, "freq_mhz": freq_val})

    return {
        "serial": serial,
        "build_type": kv.get("GMS_BUILD_TYPE", "")[:32],
        "debuggable": kv.get("GMS_DEBUGGABLE", "")[:8],
        "adbd_uid": kv.get("GMS_ADBD_UID", "")[:16],
        "adb_root": kv.get("GMS_ADB_ROOT", "")[:8],
        "fingerprint": kv.get("GMS_FINGERPRINT", "")[:160],
        "vbmeta_state": kv.get("GMS_VBMETA_STATE", "")[:32],
        "sdk": kv.get("GMS_SDK", "")[:16],
        "android_version": kv.get("GMS_RELEASE", "")[:32],
        "model": kv.get("GMS_MODEL", "")[:64],
        "wakefulness": wakefulness,
        "battery_level": battery_level,
        "battery_powered": powered,
        "storage_free_gb": storage_free_gb,
        "wifi_ssid": wifi_ssid,
        "wifi_freq_mhz": wifi_freq_mhz,
        "wifi_scanned_aps": wifi_scanned_aps,
    }


def _probe_single_device(serial: str) -> dict[str, Any]:
    if not _SAFE_SERIAL_RE.fullmatch(serial):
        return {"serial": serial, "probe_ok": False, "error": "invalid serial"}
    try:
        completed = run_local_command(
            ["adb", "-s", serial, "shell", _DEVICE_PREFLIGHT_SHELL],
            timeout=6,
        )
    except Exception as exc:
        return {"serial": serial, "probe_ok": False, "error": type(exc).__name__}
    if completed.returncode != 0:
        return {"serial": serial, "probe_ok": False, "error": f"adb exit {completed.returncode}"}
    parsed = parse_device_preflight_output(serial, completed.stdout or "")
    parsed["probe_ok"] = True
    return parsed


def run_host_preflight(config: Any, payload: dict[str, Any] | None = None) -> dict[str, Any]:
    """Run read-only host runtime, suite-module, and device readiness probes on this Worker."""
    req = payload if isinstance(payload, dict) else {}
    suite_roots = [Path(r) for r in (getattr(config, "suite_roots", None) or [])]
    data_root = getattr(config, "data_root", None)

    host_runtime = _probe_host_runtime(data_root=data_root)
    tools_path = str(req.get("tools_path") or "").strip()
    test_module = str(req.get("test_module") or "").strip()
    suite_module = _probe_suite_module(suite_roots, tools_path, test_module)

    raw_serials = req.get("device_serials") or []
    wanted_serials: list[str] = []
    if isinstance(raw_serials, list):
        for item in raw_serials[:4]:
            serial = str(item or "").split(":", 1)[-1].strip()
            if serial and serial not in wanted_serials and _SAFE_SERIAL_RE.fullmatch(serial):
                wanted_serials.append(serial)

    device_probes: dict[str, dict[str, Any]] = {}
    if wanted_serials:
        attached = {
            str(item.get("serial") or ""): item
            for item in probe_devices(include_details=False)
        }
        for serial in wanted_serials:
            dev = attached.get(serial)
            props = (dev or {}).get("properties") or {}
            protocol = str(props.get("protocol") or "adb").lower() if dev else ""
            status = str(props.get("status") or (dev or {}).get("state") or "").lower()
            if not dev:
                device_probes[serial] = {"serial": serial, "probe_ok": False, "error": "not_attached"}
            elif protocol != "adb" or status not in {"online", "device", "available"}:
                device_probes[serial] = {
                    "serial": serial,
                    "probe_ok": False,
                    "error": f"not_adb_online ({status}/{protocol})",
                }
            else:
                device_probes[serial] = _probe_single_device(serial)

    return {
        "host_runtime": host_runtime,
        "suite_module": suite_module,
        "devices": device_probes,
    }
