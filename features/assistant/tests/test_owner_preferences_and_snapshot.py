"""Regression tests for owner preferences and workspace_quick_snapshot."""

from __future__ import annotations

import json
import os
import stat
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

import pytest

from features.assistant.executor import ActionExecutor
from features.assistant.owner_preferences import (
    load_owner_preferences,
    preferences_path,
    save_owner_preferences,
)
from features.assistant.project_agent import _context
from features.assistant.response import ToolResult
from features.assistant.tools import registry
from features.auth import CurrentUser


def _make_user_request(username: str = "alice") -> SimpleNamespace:
    user = CurrentUser(id=username, username=username, role="user")
    return SimpleNamespace(
        state=SimpleNamespace(current_user=user, user={"id": username, "username": username}),
        headers={},
        cookies={},
    )


def test_owner_preferences_isolation_whitelist_redaction_and_permissions(tmp_path: Path) -> None:
    with pytest.raises(ValueError):
        save_owner_preferences("", {"preferred_devices": ["DEV1"]}, base_dir=tmp_path)
    with pytest.raises(ValueError):
        save_owner_preferences("anonymous", {"preferred_devices": ["DEV1"]}, base_dir=tmp_path)

    saved_a = save_owner_preferences(
        "alice",
        {
            "preferred_devices": ["DEV1", "DEV1", "DEV2"],
            "preferred_suites": ["cts"],
            "notes": "Bearer secret-token-abcdef123456 优先使用 A 设备",
            "unknown_field": "should-be-dropped",
        },
        base_dir=tmp_path,
    )
    assert saved_a["preferred_devices"] == ["DEV1", "DEV2"]
    assert saved_a["preferred_suites"] == ["cts"]
    assert "unknown_field" not in saved_a
    assert "secret-token-abcdef123456" not in saved_a["notes"]
    assert "updated_at" in saved_a

    # Owner isolation
    assert load_owner_preferences("bob", base_dir=tmp_path) == {}

    # Merge preserves existing fields and updates new ones
    merged_a = save_owner_preferences(
        "alice",
        {"preferred_workers": ["worker-246"]},
        merge=True,
        base_dir=tmp_path,
    )
    assert merged_a["preferred_devices"] == ["DEV1", "DEV2"]
    assert merged_a["preferred_workers"] == ["worker-246"]

    # File permissions should be owner-only (0600) on POSIX
    pref_file = preferences_path("alice", base_dir=tmp_path)
    if os.name == "posix":
        assert stat.S_IMODE(pref_file.stat().st_mode) == 0o600


def test_project_agent_context_injects_owner_preferences(tmp_path: Path) -> None:
    save_owner_preferences(
        "alice",
        {"preferred_devices": ["RK3588-01"], "preferred_lunch_targets": ["rk3588_s-userdebug"]},
        base_dir=tmp_path,
    )

    with patch("features.assistant.owner_preferences.default_preferences_dir", return_value=tmp_path):
        encoded_alice = _context({"owner_id": "alice", "messages": []}, [], message="看看设备状态")
        encoded_bob = _context({"owner_id": "bob", "messages": []}, [], message="看看设备状态")

    payload_alice = json.loads(encoded_alice)
    payload_bob = json.loads(encoded_bob)
    assert payload_alice["owner_preferences"]["preferred_devices"] == ["RK3588-01"]
    assert payload_alice["owner_preferences"]["preferred_lunch_targets"] == ["rk3588_s-userdebug"]
    assert "owner_preferences" not in payload_bob


def test_new_tools_registered_with_fail_closed_security_flags() -> None:
    snap = registry.get("workspace_quick_snapshot")
    pref_get = registry.get("assistant_preferences_get")
    pref_set = registry.get("assistant_preferences_set")

    assert snap is not None and snap.is_readonly is True and snap.requires_confirm is False
    assert pref_get is not None and pref_get.is_readonly is True and pref_get.requires_confirm is False
    assert pref_set is not None and pref_set.is_readonly is False and pref_set.requires_confirm is True


@pytest.mark.asyncio
async def test_workspace_quick_snapshot_aggregates_and_isolates_partial_failures() -> None:
    ex = ActionExecutor()
    request = _make_user_request("alice")

    with (
        patch.object(
            ex,
            "_query_devices",
            new=AsyncMock(
                return_value=ToolResult(
                    success=True,
                    tool_name="devices_list",
                    data={"devices": [{"device_id": "DEV1"}]},
                    formatted_text="当前设备 1 台，空闲 1 台。",
                )
            ),
        ),
        patch.object(
            ex,
            "_query_test_status",
            new=AsyncMock(side_effect=RuntimeError("worker timeout")),
        ),
        patch.object(
            ex,
            "_query_reports",
            new=AsyncMock(
                return_value=ToolResult(
                    success=True,
                    tool_name="reports_list",
                    data={"reports": [{"id": "rep-1"}]},
                    formatted_text="最新 CTS 报告：rep-1",
                )
            ),
        ),
    ):
        result = await ex.execute({"owner_id": "alice"}, request, "workspace_quick_snapshot", {"report_limit": 3})

    assert result.success is True
    assert result.data["partial"] is True
    assert result.data["sections"]["devices"]["success"] is True
    assert result.data["sections"]["latest_reports"]["success"] is True
    assert result.data["sections"]["test_status"]["success"] is False
    assert "worker timeout" in result.data["errors"]["test_status"]
    assert "设备状态" in result.formatted_text
    assert "最新测试报告" in result.formatted_text


@pytest.mark.asyncio
async def test_preferences_tools_end_to_end_and_reject_anonymous(tmp_path: Path) -> None:
    ex = ActionExecutor()
    anon_req = SimpleNamespace(state=SimpleNamespace(), headers={}, cookies={}, client=None)
    user_req = _make_user_request("alice")

    with patch("features.assistant.owner_preferences.default_preferences_dir", return_value=tmp_path):
        with patch("features.assistant.executor.owner_id_from_request", return_value=""):
            anon_res = await ex._query_owner_preferences({}, anon_req, {})
            assert anon_res.success is False
            anon_set = await ex._update_owner_preferences({}, anon_req, {"notes": "test"})
            assert anon_set.success is False

        set_res = await ex.execute(
            {"owner_id": "alice"},
            user_req,
            "assistant_preferences_set",
            {"preferred_devices": ["DEV-9"], "notes": "常用 CTS 回归"},
        )
        assert set_res.success is True
        assert set_res.data["preferences"]["preferred_devices"] == ["DEV-9"]

        get_res = await ex.execute({"owner_id": "alice"}, user_req, "assistant_preferences_get", {})
        assert get_res.success is True
        assert get_res.data["preferences"]["preferred_devices"] == ["DEV-9"]
        assert get_res.data["preferences"]["notes"] == "常用 CTS 回归"


@pytest.mark.asyncio
async def test_preferences_set_rejects_unauthenticated_session_fallback_and_agent_role(tmp_path: Path) -> None:
    ex = ActionExecutor()
    anon_req = SimpleNamespace(state=SimpleNamespace(), headers={}, cookies={}, client=None)
    agent_user = CurrentUser(id="agent-1", username="agent-1", role="agent")
    agent_req = SimpleNamespace(
        state=SimpleNamespace(current_user=agent_user, auth_method="agent"),
        headers={},
        cookies={},
    )

    with patch("features.assistant.owner_preferences.default_preferences_dir", return_value=tmp_path):
        # Even when session carries owner_id="alice", an unauthenticated request must fail closed.
        spoofed_res = await ex.execute(
            {"owner_id": "alice"},
            anon_req,
            "assistant_preferences_set",
            {"notes": "spoofed"},
        )
        assert spoofed_res.success is False
        assert spoofed_res.data.get("status_code") == 401
        assert not preferences_path("alice", base_dir=tmp_path).exists()

        # Machine/Agent principals may not mutate human owner preferences.
        agent_res = await ex.execute(
            {"owner_id": "alice"},
            agent_req,
            "assistant_preferences_set",
            {"notes": "from-agent"},
        )
        assert agent_res.success is False
        assert agent_res.data.get("status_code") == 403
        assert not preferences_path("alice", base_dir=tmp_path).exists()
        assert not preferences_path("agent-1", base_dir=tmp_path).exists()
