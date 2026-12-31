"""Tests for worker.preflight_probe (local & remote unified Worker preflight)."""

from __future__ import annotations

import json
from types import SimpleNamespace

from worker.preflight_probe import parse_device_preflight_output, run_host_preflight


def test_parse_device_preflight_output_extracts_screen_wifi_battery_storage():
    sample = "\n".join([
        "GMS_BUILD_TYPE=user",
        "GMS_DEBUGGABLE=0",
        "GMS_SDK=37",
        "GMS_RELEASE=17",
        "GMS_MODEL=rk3588_a17",
        "GMS_POWER=  mWakefulness=Dozing",
        "GMS_BATTERY=  AC powered: false  USB powered: true  level: 50",
        "GMS_DF_DATA=/dev/block/dm-5 24000000 2400000 21600000 10% /data",
        'GMS_WIFI=Wifi is enabled SSID: "betocq-5g-dfs-ap" Frequency: 5805 MHz RSSI: -48',
    ])
    parsed = parse_device_preflight_output("RK3588GMS3", sample)
    assert parsed["serial"] == "RK3588GMS3"
    assert parsed["build_type"] == "user"
    assert parsed["sdk"] == "37"
    assert parsed["wakefulness"] == "Dozing"
    assert parsed["battery_level"] == 50
    assert parsed["battery_powered"] is True
    assert parsed["storage_free_gb"] == 20.6
    assert parsed["wifi_ssid"] == "betocq-5g-dfs-ap"
    assert parsed["wifi_freq_mhz"] == 5805


def test_run_host_preflight_verifies_configv2_containment_and_redacts_key(tmp_path, monkeypatch):
    suite_root = tmp_path / "suites" / "android-gts-14-R3" / "android-gts"
    tools_dir = suite_root / "tools"
    testcases_dir = suite_root / "testcases"
    tools_dir.mkdir(parents=True)
    testcases_dir.mkdir(parents=True)
    (testcases_dir / "GtsBetocqAqtTests.configv2").write_text("config", encoding="utf-8")

    key_file = tmp_path / "gts-rockchip.json"
    key_file.write_text(json.dumps({
        "type": "service_account",
        "private_key_id": "3b627e4dd8b1abcdef",
        "private_key": "-----BEGIN PRIVATE KEY-----\nSUPER_SECRET_NEVER_LEAK\n-----END PRIVATE KEY-----\n",
        "client_email": "gts@example.iam.gserviceaccount.com",
    }), encoding="utf-8")
    monkeypatch.setenv("APE_API_KEY", str(key_file))
    monkeypatch.setattr(
        "worker.preflight_probe.probe_devices",
        lambda include_details=False: [
            {"serial": "RK3588GMS3", "state": "available", "properties": {"protocol": "adb", "status": "online"}},
        ],
    )
    monkeypatch.setattr(
        "worker.preflight_probe.run_local_command",
        lambda argv, timeout=6: SimpleNamespace(
            returncode=0,
            stdout=(
                "Python 3.12.16\n"
                if "--version" in argv
                else "GMS_BUILD_TYPE=user\nGMS_SDK=37\nGMS_POWER=mWakefulness=Awake\nGMS_BATTERY=level: 85 USB powered: true\nGMS_WIFI=SSID: \"callen_5G\" Frequency: 5745 MHz\n"
            ),
            stderr="",
        ),
    )

    cfg = SimpleNamespace(suite_roots=[tmp_path / "suites"], data_root=tmp_path)
    res = run_host_preflight(cfg, {
        "tools_path": str(tools_dir),
        "test_module": "GtsBetocqAqtTests",
        "device_serials": ["RK3588GMS3"],
    })
    serialized = json.dumps(res)
    assert "SUPER_SECRET_NEVER_LEAK" not in serialized
    assert res["host_runtime"]["ape_api_key"]["status"] == "valid_json"
    assert res["host_runtime"]["ape_api_key"]["key_id_prefix"] == "3b627e4d"
    assert res["suite_module"]["checked"] is True
    assert res["suite_module"]["exact_matches"] == ["android-gts-14-R3:GtsBetocqAqtTests"]
    assert res["devices"]["RK3588GMS3"]["wakefulness"] == "Awake"
    assert res["devices"]["RK3588GMS3"]["wifi_freq_mhz"] == 5745

    # Containment check: path outside suite_roots must be rejected.
    escaped = run_host_preflight(cfg, {
        "tools_path": "/etc",
        "test_module": "passwd",
    })
    assert escaped["suite_module"]["checked"] is False
    assert "outside Worker suite roots" in escaped["suite_module"]["error"]


def test_parse_device_preflight_output_extracts_root_fingerprint_and_scanned_aps():
    sample = "\n".join([
        "GMS_BUILD_TYPE=user",
        "GMS_DEBUGGABLE=1",
        "GMS_ADBD_UID=2000",
        "GMS_ADB_ROOT=0",
        "GMS_FINGERPRINT=rockchip/rk3588_a17/rk3588_a17:17/CP2A.260605.016/202610:user/release-keys",
        "GMS_VBMETA_STATE=locked",
        "GMS_SDK=37",
        "GMS_POWER=mWakefulness=Awake",
        "GMS_WIFI_SCAN=aa:bb:cc:dd:ee:01  5805  -48  1.2  betocq-5g-dfs-ap  [WPA2-PSK]|aa:bb:cc:dd:ee:02  5745  -42  1.2  betocq-5g-ap  [WPA2-PSK]",
    ])
    parsed = parse_device_preflight_output("RK3588GMS9", sample)
    assert parsed["adbd_uid"] == "2000"
    assert parsed["adb_root"] == "0"
    assert parsed["vbmeta_state"] == "locked"
    assert parsed["fingerprint"].endswith(":user/release-keys")
    assert parsed["wifi_scanned_aps"] == [
        {"ssid": "betocq-5g-dfs-ap", "freq_mhz": 5805},
        {"ssid": "betocq-5g-ap", "freq_mhz": 5745},
    ]
