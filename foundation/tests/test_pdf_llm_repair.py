"""Unit tests for selective non-thinking LLM repair of PDF code blocks."""

from __future__ import annotations

from types import SimpleNamespace

from foundation.ai import build_chat_request
from foundation.documents.pdf_llm_repair import (
    detect_code_block_anomalies,
    is_whitespace_only_edit,
    repair_pdf_markdown_code_blocks,
)


def test_detects_all_four_pdf_soft_wrap_and_dense_group_anomalies():
    # 1. Mid-identifier right-margin soft-wrap
    mid_ident = (
        "GtsIncrementalInstallProxyHostTestCases\n"
        "com.google.android.packageinstallerv2proxy.host.gts.ConcurrentInstallationHostTest#testConcurrentIns\n"
        "tallWithOneFailure\n"
        "报错信息: java.lang.AssertionError: expected:<SUCCESS> but was:<FAILURE>"
    )
    assert "mid_identifier_wrap" in detect_code_block_anomalies(mid_ident, "text")

    # 2. Dangling assertion colon wrap + dense multi-group entries with 0 blank lines
    dense_assertions = (
        "CtsDrmTestCases\n"
        "android.drm.cts.DRMTest#testForwardLockAccess\n"
        "报错信息: FAILURE: java.lang.RuntimeException: setDataSource failed\n"
        "CtsOsHostTestCases\n"
        "android.os.cts.BuildHostTests#testIsSecureUserBuild\n"
        "报错信息: FAILURE: org.junit.ComparisonFailure: Must be a user build expected:<user[debug]> but was:\n"
        "<user[]>\n"
        "CtsOsTestCases\n"
        "android.os.cts.BuildVersionTest#testBuildFingerprint\n"
        "报错信息: FAILURE: junit.framework.ComparisonFailure: Variant expected:<user[]> but was:\n"
        "<user[debug]>"
    )
    reasons_dense = detect_code_block_anomalies(dense_assertions, "text")
    assert "dangling_assertion_wrap" in reasons_dense
    assert "dense_multi_group_entries" in reasons_dense

    # 3. Shell continuation line with inline comment wrapped onto next line
    shell_comment = (
        "hidl-gen -L hash \\\n"
        "    -r rockchip.hardware:vendor/rockchip/hardware/interfaces \\   ## 替换hidl_package_root定义的\n"
        "name:path\n"
        "    -r android.hardware:hardware/interfaces \\"
    )
    assert "shell_comment_wrap" in detect_code_block_anomalies(shell_comment, "text")

    # 4. Unclosed numeric interval bracket split across lines
    interval_wrap = (
        "VtsHalSensorsV1_0TargetTest\n"
        "PerInstance/SensorsHidlTest#AccelerometerStreamingOperationSlow/0_default\n"
        "报错信息: Event @ ... (8.6287, -0.603339, 1.13006) has norm 8.72328, which is beyond range [8.80665,\n"
        "10.8067]\n"
        "解决方法: echo 1 > /sys/class/sensor_class/accel_calibration"
    )
    assert "unclosed_interval_wrap" in detect_code_block_anomalies(interval_wrap, "text")


def test_clean_code_blocks_trigger_zero_llm_calls():
    markdown = (
        "## 配置说明\n\n"
        "```bash\n"
        "cat kernel-4.19/.config | grep CONFIG_INCREMENTAL_FS\n"
        "# CONFIG_INCREMENTAL_FS is not set\n"
        "```\n\n"
        "```python\n"
        "def add(a: int, b: int) -> int:\n"
        "    return a + b\n"
        "```\n"
    )
    called = False

    def _invoker(_batch):
        nonlocal called
        called = True
        return {}

    result, stats = repair_pdf_markdown_code_blocks(markdown, enabled=True, invoker=_invoker)
    assert result == markdown
    assert not called
    assert stats["total_blocks"] == 2
    assert stats["flagged_blocks"] == 0
    assert stats["skipped_reason"] == "no_anomalies"


def test_valid_whitespace_repair_applied_and_hallucination_atomically_reverted():
    block0 = (
        "GtsIncrementalInstallProxyHostTestCases\n"
        "com.google.android.packageinstallerv2proxy.host.gts.ConcurrentInstallationHostTest#testConcurrentIns\n"
        "tallWithOneFailure"
    )
    block0_fixed = (
        "GtsIncrementalInstallProxyHostTestCases\n"
        "com.google.android.packageinstallerv2proxy.host.gts.ConcurrentInstallationHostTest#testConcurrentInstallWithOneFailure"
    )
    block1 = (
        "VtsHalSensorsV1_0TargetTest\n"
        "报错信息: norm 8.72328, which is beyond range [8.80665,\n"
        "10.8067]"
    )
    # 1-character hallucination: 10.8067 -> 10.8068
    block1_hallucinated = (
        "VtsHalSensorsV1_0TargetTest\n"
        "报错信息: norm 8.72328, which is beyond range [8.80665, 10.8068]"
    )

    markdown = f"前缀说明。\n\n```text\n{block0}\n```\n\n中间正文。\n\n```text\n{block1}\n```\n\n尾部说明。"

    def _invoker(batch):
        ids = [item["id"] for item in batch]
        assert ids == ["0", "1"]
        return {
            "0": block0_fixed,
            "1": block1_hallucinated,
        }

    repaired, stats = repair_pdf_markdown_code_blocks(markdown, enabled=True, invoker=_invoker)
    assert block0_fixed in repaired
    # Block 1 must atomically revert to the exact original Layer 1 text
    assert block1 in repaired
    assert "10.8068" not in repaired
    assert "前缀说明。" in repaired and "中间正文。" in repaired and "尾部说明。" in repaired
    assert stats["flagged_blocks"] == 2
    assert stats["repaired_blocks"] == 1
    assert stats["rejected_blocks"] == 1


def test_whitespace_gate_rejects_any_non_whitespace_mutation():
    original = "range [8.80665,\n10.8067]"
    assert is_whitespace_only_edit(original, "range [8.80665, 10.8067]")
    assert not is_whitespace_only_edit(original, "range [8.80665, 10.8068]")
    assert not is_whitespace_only_edit(original, "range [8.80665, 10.8067] # ok")
    assert not is_whitespace_only_edit(original, "range [8.80665, 10.8067")


def test_graceful_degradation_when_disabled_unconfigured_or_error(monkeypatch):
    anomalous_md = (
        "```text\n"
        "报错信息: norm 8.72328, which is beyond range [8.80665,\n"
        "10.8067]\n"
        "```"
    )

    # 1. Explicitly disabled via env
    monkeypatch.setenv("GMS_PDF_LLM_REPAIR", "0")
    out_disabled, stats_disabled = repair_pdf_markdown_code_blocks(anomalous_md)
    assert out_disabled == anomalous_md
    assert stats_disabled["skipped_reason"] == "disabled"

    # 2. Enabled, but ai_models disabled / unconfigured
    from foundation.ai import ModelGateway

    monkeypatch.setenv("GMS_PDF_LLM_REPAIR", "1")
    monkeypatch.setattr("foundation.ai.get_model_gateway", lambda config=None: ModelGateway({}))
    out_unconf, stats_unconf = repair_pdf_markdown_code_blocks(anomalous_md)
    assert out_unconf == anomalous_md
    assert stats_unconf["skipped_reason"] == "provider_unconfigured"

    # 3. Invoker raises an unexpected runtime error
    def _boom(_batch):
        raise RuntimeError("network timeout")

    out_err, stats_err = repair_pdf_markdown_code_blocks(anomalous_md, enabled=True, invoker=_boom)
    assert out_err == anomalous_md
    assert stats_err["unchanged_blocks"] == 1


def test_default_invoker_uses_zero_temperature_and_disables_thinking(monkeypatch):
    from foundation.ai import ModelGateway

    captured: list[dict] = []
    fake_gateway = ModelGateway(
        {
            "enabled": True,
            "primary_provider": "primary",
            "providers": {
                "primary": {
                    "enabled": True,
                    "base_url": "https://example.invalid/v1",
                    "model": "qwen-fast",
                    "api_key": "test-key",
                    "temperature": 0.7,
                }
            },
        }
    )

    def _fake_invoke(
        provider_name,
        provider_cfg,
        *,
        messages,
        max_tokens,
        system_prompt="",
        thinking_policy="default",
        temperature=None,
        **_extra,
    ):
        effective_cfg = dict(provider_cfg)
        if temperature is not None:
            effective_cfg["temperature"] = temperature
        if thinking_policy == "disable":
            effective_cfg["disable_thinking"] = True
        _, _, req_data, _ = build_chat_request(
            provider_name,
            effective_cfg,
            messages=messages,
            max_tokens=max_tokens,
            system_prompt=system_prompt,
        )
        captured.append(req_data)
        return SimpleNamespace(
            success=True,
            text='{"blocks": {"0": "报错信息: norm 8.72328, which is beyond range [8.80665, 10.8067]"}}',
            error="",
            state="complete",
            status_code=200,
            truncated=False,
            stopped=False,
            exit_confirmed=True,
        )

    monkeypatch.setattr("foundation.ai.get_model_gateway", lambda config=None: fake_gateway)
    monkeypatch.setattr("foundation.ai.gateway.invoke_chat_completion", _fake_invoke)

    anomalous_md = (
        "```text\n"
        "报错信息: norm 8.72328, which is beyond range [8.80665,\n"
        "10.8067]\n"
        "```"
    )
    repaired, stats = repair_pdf_markdown_code_blocks(anomalous_md, enabled=True)
    assert "[8.80665, 10.8067]" in repaired
    assert stats["repaired_blocks"] == 1
    assert len(captured) == 1
    assert captured[0]["temperature"] == 0.0
    assert captured[0]["disable_thinking"] is True
    assert captured[0]["enable_thinking"] is False


def test_no_false_positives_on_consecutive_package_or_path_lines():
    clean_paths = (
        "out/target/product/rk3588s_t/system/build.prop\n"
        "out/target/product/rk3588s_t/vendor/build.prop\n"
        "device/rockchip/common/security/bluetooth.x509.pem\n"
        "packages/modules/Bluetooth/android/app/certs/com.android.bluetooth.x509.pem\n"
        "vendor/partner_modules/build/certificates/bluetooth.x509.pem"
    )
    assert detect_code_block_anomalies(clean_paths, "text") == []

    clean_tests = (
        "GtsUsbHostTestCases\n"
        "com.google.android.gts.usb.AccessoryModeHostTest#usbAccessoryModeIsImplemented\n"
        "com.google.android.gts.usb.AccessoryModeHostTest#switchToAccessoryModeFromOtherFunctions\n"
        "android.os.cts.StaticSharedLibsHostTests#testPruneUnusedStaticSharedLibraries_reboot_fullMode\n"
        "android.os.cts.StaticSharedLibsHostTests#testPruneUnusedStaticSharedLibraries_reboot_instantMode"
    )
    assert detect_code_block_anomalies(clean_tests, "text") == []


def test_detects_uppercase_numeric_tails_inline_comments_and_keyval_intervals():
    upper_tail = (
        "WvtsDeviceTestCases\n"
        "com.google.android.wvts.WidevineVP9WebMPlaybackTests#testVP9WebMCencSubSampleL3WithU\n"
        "HD60 \\\n"
        "com.google.android.wvts.WidevineVP9WebMPlaybackTests#testVP9WebMCencSuperFramesL3WithUHD3\n"
        "0"
    )
    assert "mid_identifier_wrap" in detect_code_block_anomalies(upper_tail, "text")

    keyval_interval = (
        "报错信息: (Battery power source is connected: ac=1, usb=1,\n"
        "wireless=0)"
    )
    assert "unclosed_interval_wrap" in detect_code_block_anomalies(keyval_interval, "text")

    inline_hash = (
        "DEFAULT_KEY := device/rockchip/common/security/testkey    ## 直接修改可能不\n"
        "生效"
    )
    assert "shell_comment_wrap" in detect_code_block_anomalies(inline_hash, "makefile")

    long_error = (
        "java.lang.IllegalStateException: Privileged permission (com.google.android.partnerGoogle) not in privapp-permissions\n"
        "allowlist"
    )
    assert "long_line_soft_wrap" in detect_code_block_anomalies(long_error, "text")


def test_anthropic_provider_request_disables_thinking(monkeypatch):
    from foundation.ai import ModelGateway

    captured: list[tuple[str, dict, dict]] = []
    fake_gateway = ModelGateway(
        {
            "enabled": True,
            "primary_provider": "oai",
            "providers": {
                "oai": {
                    "enabled": True,
                    "base_url": "http://172.16.14.248:3000/v1",
                    "model": "deepseek-v4.1-flash",
                    "api_format": "anthropic",
                    "api_key": "dummy-key",
                }
            },
        }
    )

    def _fake_invoke(
        provider_name,
        provider_cfg,
        *,
        messages,
        max_tokens,
        system_prompt="",
        thinking_policy="default",
        temperature=None,
        **_extra,
    ):
        effective_cfg = dict(provider_cfg)
        if temperature is not None:
            effective_cfg["temperature"] = temperature
        if thinking_policy == "disable":
            effective_cfg["disable_thinking"] = True
        url, headers, req_data, api_format = build_chat_request(
            provider_name,
            effective_cfg,
            messages=messages,
            max_tokens=max_tokens,
            system_prompt=system_prompt,
        )
        assert api_format == "anthropic"
        captured.append((url, headers, req_data))
        return SimpleNamespace(
            success=True,
            text='{"blocks": {"0": "range [8.80665, 10.8067]"}}',
            error="",
            state="complete",
            status_code=200,
            truncated=False,
            stopped=False,
            exit_confirmed=True,
        )

    monkeypatch.setattr("foundation.ai.get_model_gateway", lambda config=None: fake_gateway)
    monkeypatch.setattr("foundation.ai.gateway.invoke_chat_completion", _fake_invoke)

    repaired, stats = repair_pdf_markdown_code_blocks(
        "```text\nrange [8.80665,\n10.8067]\n```",
        enabled=True,
    )
    assert "[8.80665, 10.8067]" in repaired
    assert stats["repaired_blocks"] == 1
    assert len(captured) == 1
    url, headers, req_data = captured[0]
    assert url == "http://172.16.14.248:3000/v1/messages"
    assert headers["x-api-key"] == "dummy-key"
    assert req_data["disable_thinking"] is True
    assert req_data["skip_reasoning"] is True


def test_deterministic_code_wrap_repairs_all_three_classes():
    from foundation.documents.pdf_native_fidelity import repair_deterministic_code_text

    # 1. Mid-identifier wraps on #-qualified test methods (#173, #180, #216, #249 patterns)
    ident_sample = (
        "CtsDevicePolicyTestCases\n"
        "android.devicepolicy.cts.DefaultSmsApplicationTest#setDefaultSmsApplication_notSmsCapable_unchan\n"
        "ged[IncludeRunOnDeviceOwnerUser]\n"
        "CtsNativeHardwareTestCases\n"
        "android.hardware.nativehardware.cts.AHardwareBufferNativeTests#SingleLayer_DepthTest_DepthAffects\n"
        "DrawAcrossContexts_D32_FLOAT\n"
        "GtsPermissionTestCases\n"
        "com.google.android.permission.gts.DefaultPermissionGrantPolicyTest#testDefaultGrantsWithRemoteExc\n"
        "eptions"
    )
    fixed_ident = repair_deterministic_code_text(ident_sample)
    assert "notSmsCapable_unchanged[IncludeRunOnDeviceOwnerUser]" in fixed_ident
    assert "DepthAffectsDrawAcrossContexts_D32_FLOAT" in fixed_ident
    assert "testDefaultGrantsWithRemoteExceptions" in fixed_ident

    # 2. Unclosed numeric & key=val interval wraps (#229, #71 patterns)
    interval_sample = (
        "报错信息：Event @ ... has norm 8.72328, which is beyond range [8.80665,\n"
        "10.8067]\n"
        "status=(ac=1, usb=1,\n"
        "wireless=0)"
    )
    fixed_interval = repair_deterministic_code_text(interval_sample)
    assert "range [8.80665, 10.8067]" in fixed_interval
    assert "(ac=1, usb=1, wireless=0)" in fixed_interval

    # 3. Inline ## CJK comment wraps (#233, #93) without merging real next CLI commands (#123)
    comment_sample = (
        "hidl-gen -L hash \\\n"
        "    -r rockchip.hardware:vendor/rockchip/hardware/interfaces \\   ## 替换hidl_package_root定义的\n"
        "name:path\n"
        "    -r android.hardware:hardware/interfaces \\\n"
        "PRODUCT_DEFAULT_DEV_CERTIFICATE := build/security/releasekey   ## 直接修改可能不\n"
        "生效\n"
        "fastboot oem at-lock-vboot                             ## RK3572 使用 fastboot oem board:lock\n"
        "fastboot reboot fastboot"
    )
    fixed_comment = repair_deterministic_code_text(comment_sample)
    assert "## 替换hidl_package_root定义的 name:path" in fixed_comment
    assert "## 直接修改可能不生效" in fixed_comment
    assert "board:lock\nfastboot reboot fastboot" in fixed_comment


def test_project_whitespace_edits_recovers_minor_punctuation_and_char_drift():
    from foundation.documents.pdf_llm_repair import (
        is_whitespace_only_edit,
        project_whitespace_edits,
        repair_pdf_markdown_code_blocks,
    )

    original = (
        "报错信息：Event @ 123 has norm 8.72328, which is beyond range [8.80665,\n"
        "10.8067]"
    )
    # LLM joins the wrap accurately but accidentally converts full-width `：` to `:`
    candidate_punct = (
        "报错信息:Event @ 123 has norm 8.72328, which is beyond range [8.80665, 10.8067]"
    )
    projected = project_whitespace_edits(original, candidate_punct)
    assert projected is not None
    assert "报错信息：" in projected
    assert "[8.80665, 10.8067]" in projected
    assert is_whitespace_only_edit(original, projected)

    # Hallucinated/truncated output must still be rejected
    assert project_whitespace_edits(original, "报错信息：shortened") is None

    # End-to-end integration via repair_pdf_markdown_code_blocks
    md = f"```text\n{original}\n```"
    repaired_md, stats = repair_pdf_markdown_code_blocks(
        md,
        enabled=True,
        invoker=lambda batch: {batch[0]["id"]: candidate_punct},
    )
    assert stats["repaired_blocks"] == 1
    assert stats["rejected_blocks"] == 0
    assert "报错信息：" in repaired_md
    assert "[8.80665, 10.8067]" in repaired_md


def test_v25_prunes_false_positive_anomalies():
    from foundation.documents.pdf_llm_repair import detect_code_block_anomalies

    fastboot_block = (
        "adb reboot bootloader\n"
        "fastboot oem at-lock-vboot                             ## RK3572 使用 fastboot oem board:lock\n"
        "fastboot reboot fastboot\n"
        "fastboot reboot"
    )
    assert detect_code_block_anomalies(fastboot_block, "bash") == []

    diff_block = (
        "Android_SDK/device/rockchip/rk3588$ git diff ./\n"
        "--- a/overlay/frameworks/base/packages/SettingsProvider/res/values/defaults.xml\n"
        "+++ b/overlay/frameworks/base/packages/SettingsProvider/res/values/defaults.xml\n"
        "+    <integer name=\"def_screen_off_timeout\">60000</integer>"
    )
    assert detect_code_block_anomalies(diff_block, "diff") == []


def test_binary_split_retry_recovers_invalid_json_payload(monkeypatch):
    import foundation.documents.pdf_llm_repair as mod

    assert mod.DEFAULT_BATCH_SIZE == 3

    b0 = "报错信息：Event @ 1 has norm 8.72, which is beyond range [8.80665,\n10.8067]"
    b1 = "报错信息：Event @ 2 has norm 8.73, which is beyond range [8.80665,\n10.8068]"
    b2 = "报错信息：Event @ 3 has norm 8.74, which is beyond range [8.80665,\n10.8069]"
    md = f"```text\n{b0}\n```\n\n```text\n{b1}\n```\n\n```text\n{b2}\n```"

    from foundation.ai import ModelGateway

    fake_gateway = ModelGateway(
        {
            "enabled": True,
            "primary_provider": "oai",
            "providers": {"oai": {"enabled": True, "base_url": "http://x", "model": "m"}},
        }
    )
    monkeypatch.setattr("foundation.ai.get_model_gateway", lambda config=None: fake_gateway)

    seen_batches: list[list[str]] = []

    def _fake_batch_invoker(batch, *, timeout):
        ids = [item["id"] for item in batch]
        seen_batches.append(ids)
        # Simulate block "1" poisoning any batch containing it with invalid_json_payload
        if "1" in ids:
            return None, "invalid_json_payload"
        return {
            item["id"]: item["code"].replace(",\n", ", ")
            for item in batch
        }, ""

    monkeypatch.setattr(mod, "_default_batch_invoker", _fake_batch_invoker)
    repaired_md, stats = mod.repair_pdf_markdown_code_blocks(md, enabled=True)

    assert seen_batches == [["0", "1", "2"], ["0"], ["1", "2"], ["1"], ["2"]]
    assert stats["split_retries"] == 2
    assert stats["repaired_blocks"] == 2
    assert stats["unchanged_blocks"] == 1
    assert "[8.80665, 10.8067]" in repaired_md
    assert "[8.80665,\n10.8068]" in repaired_md
    assert "[8.80665, 10.8069]" in repaired_md

    # Non-JSON provider errors must not trigger binary split retries
    seen_batches.clear()
    monkeypatch.setattr(mod, "_default_batch_invoker", lambda batch, *, timeout: (None, "provider_error"))
    _, err_stats = mod.repair_pdf_markdown_code_blocks(md, enabled=True)
    assert err_stats["split_retries"] == 0
    assert err_stats["batches"] == 1
    assert err_stats["skipped_reason"] == "provider_error"

