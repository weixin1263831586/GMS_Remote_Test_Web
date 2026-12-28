"""Daily Brief 单元测试：模型校验、快照指纹/增量、配置归一化、定时触发选择与 case_fact 映射。"""

from __future__ import annotations

import unittest
from pathlib import Path
from tempfile import TemporaryDirectory
from types import SimpleNamespace
from unittest.mock import patch

from features.kkagent import list_agent_profiles
from features.redmine.daily_brief import cli as daily_brief_cli
from features.redmine.daily_brief.case_fact import build_case_fact_from_brief
from features.redmine.daily_brief.config import (
    analyzer_env_extra,
    build_brief_analyzer,
    list_daily_brief_model_options,
    normalize_daily_brief_config,
)
from features.redmine.daily_brief.models import (
    DailyBriefIssue,
    DailyBriefRun,
    base_priority_score,
    priority_from_score,
    validate_issue_result,
)
from features.redmine.daily_brief.snapshot import (
    brief_date_today,
    detect_delta,
    issue_fingerprint,
)


class ValidIssueResultTests(unittest.TestCase):
    def _valid(self) -> dict:
        return {
            "problem_summary": "CTS security 失败",
            "customer_request": "客户要求定位失败原因",
            "current_blocker": "待确认",
            "root_cause": "未确认",
            "missing_information": [],
            "suggested_reply_en": "",
            "suggested_reply_zh": "",
            "recommended_actions": [{"step": 1, "action": "复查 logcat"}],
            "suggested_solution": "升级安全补丁后重跑",
            "detailed_report": "## 一、问题概况\n\n| 项目 | 内容 |\n|---|---|\n| Issue | #1 |",
            "evidence": [{"source": "journal", "reference": "#12", "fact": "…"}],
            "similar_issues": [],
            "history_checked": True,
            "confidence": 0.85,
            "root_cause_type": "likely",
            "risk": "medium",
        }

    def test_valid_result_passes(self):
        self.assertEqual(validate_issue_result(self._valid()), [])

    def test_unknown_fields_are_canonicalized_away(self):
        """extra=ignore 后未知字段不得进入持久层。"""
        result = self._valid()
        result["legacy_old_field"] = "x"
        result["hallucinated_field"] = {"deep": True}
        self.assertEqual(validate_issue_result(result), [])
        self.assertNotIn("legacy_old_field", result)
        self.assertNotIn("hallucinated_field", result)
        self.assertNotIn("history_checked", result)  # 运行时字段由 gate 写回
        self.assertEqual(result["result_schema_version"], 2)

    def test_missing_required_field_fails(self):
        result = self._valid()
        result.pop("suggested_solution")
        errors = validate_issue_result(result)
        self.assertTrue(any("suggested_solution" in e for e in errors))

    def test_missing_risk_is_required_field(self):
        result = self._valid()
        result.pop("risk")
        errors = validate_issue_result(result)
        self.assertTrue(any("risk" in e for e in errors))

    def test_detailed_report_type_is_checked(self):
        result = self._valid()
        result["detailed_report"] = {"not": "a string"}
        errors = validate_issue_result(result)
        self.assertTrue(any("detailed_report" in e for e in errors))

    def test_invalid_confidence_and_enums(self):
        result = self._valid()
        result["confidence"] = 1.7
        result["root_cause_type"] = "maybe"
        result["risk"] = "extreme"
        errors = validate_issue_result(result)
        self.assertTrue(any("confidence" in e for e in errors))
        self.assertTrue(any("root_cause_type" in e for e in errors))
        self.assertTrue(any("risk" in e for e in errors))

    def test_missing_confidence_is_not_inferred_from_root_cause(self):
        result = self._valid()
        result.pop("confidence")
        assert "missing field: confidence" in validate_issue_result(result)
        assert "confidence" not in result

    def test_confidence_requires_explicit_number(self):
        for word in ("confirmed", "likely", "HIGH", "0.8", "unknown"):
            result = self._valid()
            result["confidence"] = word
            assert any("confidence" in error for error in validate_issue_result(result))

    def test_uninterpretable_confidence_still_rejected(self):
        result = self._valid()
        for bogus in ("very likely", ["likely"], {"v": 1}, True, 1.7, "-0.2"):
            result["confidence"] = bogus
            errors = validate_issue_result(dict(result))
            self.assertTrue(
                any("confidence" in e for e in errors), f"bogus={bogus!r}"
            )

    def test_low_confidence_forces_human_review(self):
        result = self._valid()
        result["confidence"] = 0.4
        validate_issue_result(result)
        self.assertTrue(result["needs_human_review"])


class PriorityRuleTests(unittest.TestCase):
    def test_stale_urgent_issue_scores_highest(self):
        entry = {
            "buckets": ["waiting_my_reply", "no_reply_3_days"],
            "priority_name": "Urgent",
            "unreplied_days": 4.0,
            "attachment_count": 3,
        }
        score = base_priority_score(entry)
        self.assertGreaterEqual(score, 70)
        self.assertEqual(priority_from_score(score), "P1")

    def test_waiting_only_low_priority(self):
        entry = {
            "buckets": ["waiting_my_reply"],
            "priority_name": "Normal",
            "unreplied_days": 0.0,
            "attachment_count": 0,
        }
        self.assertEqual(priority_from_score(base_priority_score(entry)), "P3")

    def test_score_is_deterministic(self):
        entry = {"buckets": ["no_reply_3_days"], "unreplied_days": 3.2, "attachment_count": 1}
        self.assertEqual(base_priority_score(entry), base_priority_score(dict(entry)))


class FingerprintTests(unittest.TestCase):
    def test_fingerprint_changes_with_content(self):
        base = {
            "issue_id": 9,
            "updated_on": "t1",
            "attachment_count": 1,
            "last_external_reply_at": "",
            "last_owner_reply_at": "",
        }
        self.assertNotEqual(issue_fingerprint(base), issue_fingerprint({**base, "updated_on": "t2"}))
        self.assertEqual(issue_fingerprint(base), issue_fingerprint(dict(base)))


class DetectDeltaTests(unittest.TestCase):
    def test_changed_added_removed(self):
        old = [{"issue_id": 1, "fingerprint": "a"}, {"issue_id": 2, "fingerprint": "b"}]
        new = [{"issue_id": 1, "fingerprint": "a2"}, {"issue_id": 3, "fingerprint": "c"}]
        delta = detect_delta(old, new)
        self.assertEqual([e["issue_id"] for e in delta["changed"]], [1, 3])
        self.assertEqual(delta["no_longer_pending"], [2])

    def test_unchanged_issues_are_skipped(self):
        old = [{"issue_id": 1, "fingerprint": "a"}]
        self.assertEqual(detect_delta(old, [dict(old[0])])["changed"], [])

    def test_missing_fingerprint_counts_as_changed(self):
        self.assertEqual(len(detect_delta([{"issue_id": 1}], [{"issue_id": 1}])["changed"]), 1)


class ModelRowTests(unittest.TestCase):
    def test_run_and_issue_rows_roundtrip_fields(self):
        run = DailyBriefRun(owner_id="u1", brief_date="2026-09-13", mode="nightly", run_id="db_x")
        row = run.to_row()
        self.assertEqual(row["owner_id"], "u1")
        self.assertEqual(row["report_json"], {})
        issue = DailyBriefIssue(run_id="db_x", issue_id=42, buckets=["waiting_my_reply"])
        self.assertEqual(issue.to_row()["buckets"], ["waiting_my_reply"])

    def test_brief_date_today_format(self):
        self.assertRegex(brief_date_today(), r"^\d{4}-\d{2}-\d{2}$")


class SimilarIssuesValidationTests(unittest.TestCase):
    """similar_issues schema 与 runtime-owned history_checked 边界。"""

    def _valid(self) -> dict:
        base = ValidIssueResultTests._valid(self)
        base["similar_issues"] = [
            {
                "issue_id": 646504,
                "subject": "RK3576 SSI merge",
                "similarity": "same",
                "reusable_fix": "同 SSI merge 流程可复用",
                "reference_fact": "结案 #33",
            },
        ]
        base["history_checked"] = True
        return base

    def test_valid_v4_result_passes(self):
        self.assertEqual(validate_issue_result(self._valid()), [])

    def test_missing_similar_issues_fails(self):
        result = ValidIssueResultTests._valid(self)
        result.pop("similar_issues")
        errors = validate_issue_result(result)
        self.assertTrue(any("similar_issues" in e for e in errors))

    def test_invalid_similar_entry_rejected_without_guessing(self):
        result = self._valid()
        result["similar_issues"] = [
            {"issue_id": "not-a-number", "similarity": "same"},
            {"issue_id": 123, "similarity": "bogus"},
        ]
        errors = validate_issue_result(result)
        self.assertTrue(any("issue_id" in e for e in errors))
        self.assertTrue(any("similarity" in e for e in errors))
        self.assertEqual(result["similar_issues"][1]["similarity"], "bogus")

    def test_history_checked_is_ignored_by_model_schema(self):
        """该字段由 runtime tool trace 覆写，模型缺失或乱填都不采信。"""
        for bogus in ("yes", "false", "no", 1, 0):
            result = self._valid()
            result["history_checked"] = bogus
            errors = validate_issue_result(result)
            self.assertFalse(any("history_checked" in e for e in errors))
        result = self._valid()
        result.pop("history_checked")
        self.assertEqual(validate_issue_result(result), [])


# ==== Daily Brief Config Tests ====


def test_agent_profiles_list_only_local_kkagent_profile_names():
    with TemporaryDirectory() as tmp:
        profiles_root = Path(tmp)
        (profiles_root / "kkagent-local.toml").write_text(
            'profile = "kkagent-local"\nclient = "kkagent"\n', encoding="utf-8"
        )
        (profiles_root / "codex-local.toml").write_text(
            'profile = "codex-local"\nclient = "codex"\n', encoding="utf-8"
        )
        (profiles_root / "invalid name.toml").write_text(
            'client = "kkagent"\n', encoding="utf-8"
        )
        assert list_agent_profiles(profiles_root) == {
            "profiles": ["kkagent-local"],
            "default_profile": "kkagent-local",
        }


def test_system_model_options_are_enabled_and_secret_free():
    options = list_daily_brief_model_options({
        "enabled": True,
        "primary_provider": "local",
        "providers": {
            "remote": {
                "enabled": True,
                "model": "remote-model",
                "display_name": "Remote Model",
                "api_key": "must-not-leak",
                "base_url": "https://private.example",
            },
            "local": {
                "enabled": True,
                "model": "glm-5.3-flash",
                "display_name": "GLM Local",
                "api_key": "must-not-leak",
            },
            "disabled": {"enabled": False, "model": "disabled-model"},
        },
    })
    assert options == {
        "default_model": "glm-5.3-flash",
        "models": [
            {"model": "glm-5.3-flash", "display_name": "GLM Local", "provider": "local"},
            {"model": "remote-model", "display_name": "Remote Model", "provider": "remote"},
        ],
    }


def test_device_serial_normalized_and_env_sets_toolsets():
    config = normalize_daily_brief_config({
        "agent_profile": "kk",
        "device_serial": "RK3572GMS7",
    })
    assert config["device_serial"] == "RK3572GMS7"
    env = analyzer_env_extra("kk", config["device_serial"])
    assert env["GMS_MCP_TOOLSETS"] == "evidence,device_evidence"
    # 无 serial 时保持 evidence-only
    assert "GMS_MCP_TOOLSETS" not in analyzer_env_extra("kk")
    # 不存在 thinking-effort 覆盖通道：env 里绝不出现假配置键
    # （kkagent 0.4.x 只认 config.toml 的 [thinking].effort /
    # models.<name>.default_effort，无任何按次 env/CLI 覆盖）。
    assert "KKAGENT_THINKING_EFFORT" not in analyzer_env_extra("kk")
    # 非法 serial（注入字符）被拒绝
    assert normalize_daily_brief_config({"device_serial": "a; rm -rf"})["device_serial"] == ""
    assert normalize_daily_brief_config({"device_serial": ""})["device_serial"] == ""


def test_analysis_budget_is_not_a_setting():
    config = normalize_daily_brief_config({})
    assert "max_turns" not in config
    assert "issue_timeout_seconds" not in config
    analyzer = build_brief_analyzer(config)
    assert analyzer.max_turns == 0
    assert analyzer.timeout_seconds == 0


def test_trigger_time_defaults_to_midnight_and_rejects_invalid_values():
    assert normalize_daily_brief_config({})["trigger_time"] == "00:00"
    assert normalize_daily_brief_config({"trigger_time": "08:30"})["trigger_time"] == "08:30"
    assert normalize_daily_brief_config({"trigger_time": "24:00"})["trigger_time"] == "00:00"
    assert normalize_daily_brief_config({"trigger_time": "8:30"})["trigger_time"] == "00:00"


def test_delta_schedule_defaults_and_normalization():
    assert normalize_daily_brief_config({})["delta_enabled"] is True
    assert normalize_daily_brief_config({})["delta_trigger_time"] == "06:00"
    assert normalize_daily_brief_config({
        "delta_enabled": False,
        "delta_trigger_time": "09:15",
    })["delta_enabled"] is False
    assert normalize_daily_brief_config({
        "delta_enabled": False,
        "delta_trigger_time": "09:15",
    })["delta_trigger_time"] == "09:15"
    assert normalize_daily_brief_config({"delta_trigger_time": "9:15"})[
        "delta_trigger_time"
    ] == "06:00"


# ==== Daily Brief CLI Scheduled-Owner Selection Tests ====


def test_scheduled_owner_selection_uses_each_mode_trigger_time():
    with TemporaryDirectory() as tmp:
        data_root = Path(tmp)
        owners_root = data_root / "redmine" / "by_user"
        for owner_id in ("midnight", "morning", "delta-disabled", "disabled"):
            (owners_root / owner_id).mkdir(parents=True)
        services = {
            "midnight": SimpleNamespace(
                get_config=lambda: {
                    "enabled": True,
                    "trigger_time": "00:00",
                    "delta_enabled": True,
                    "delta_trigger_time": "06:00",
                }
            ),
            "morning": SimpleNamespace(
                get_config=lambda: {
                    "enabled": True,
                    "trigger_time": "08:30",
                    "delta_enabled": True,
                    "delta_trigger_time": "09:15",
                }
            ),
            "delta-disabled": SimpleNamespace(
                get_config=lambda: {
                    "enabled": True,
                    "trigger_time": "00:00",
                    "delta_enabled": False,
                    "delta_trigger_time": "06:00",
                }
            ),
            "disabled": SimpleNamespace(
                get_config=lambda: {
                    "enabled": False,
                    "trigger_time": "08:30",
                    "delta_enabled": True,
                    "delta_trigger_time": "06:00",
                }
            ),
        }
        with patch("foundation.config.settings", SimpleNamespace(data_root=data_root)), patch.object(
            daily_brief_cli, "_owner_service", side_effect=lambda owner_id: services[owner_id]
        ), patch("features.redmine.daily_brief.owner_policy.is_daily_brief_owner_eligible", return_value=True):
            assert daily_brief_cli._enabled_owner_ids(trigger_time="00:00") == [
                "delta-disabled",
                "midnight",
            ]
            assert daily_brief_cli._enabled_owner_ids(trigger_time="08:30") == ["morning"]
            assert daily_brief_cli._enabled_owner_ids() == [
                "delta-disabled",
                "midnight",
                "morning",
            ]
            assert daily_brief_cli._enabled_owner_ids(
                trigger_time="06:00", mode="delta"
            ) == ["midnight"]
            assert daily_brief_cli._enabled_owner_ids(
                trigger_time="09:15", mode="delta"
            ) == ["morning"]


# ==== Daily Brief Case Fact Mapping Tests ====


def _case_fact_run() -> DailyBriefRun:
    return DailyBriefRun(
        owner_id="o",
        brief_date="2026-09-15",
        mode="manual",
        run_id="db_test",
        status="completed",
    )


def _case_fact_record(result: dict) -> DailyBriefIssue:
    return DailyBriefIssue(
        run_id="db_test",
        issue_id=646220,
        buckets=["no_reply_3_days"],
        subject="3572S-A16 VTS vts_ltp_test_arm_64 fail",
        status="completed",
        result=result,
    )


class BuildCaseFactTests(unittest.TestCase):
    def test_maps_core_fields(self):
        result = {
            "problem_summary": "VTS listmount04 fail\n第二行不进入",
            "root_cause": "内核 stable backport 改了错误码",
            "suggested_solution": "① 用 r4 套件补审批",
            "suggested_reply_zh": "您好，已定位……",
            "recommended_actions": [
                {"step": 1, "action": "确认设备"},
                {"step": 2, "action": "复现并对比"},
            ],
            "confidence": 0.85,
            "evidence": [{"source": "attachment", "reference": "x", "fact": "y"}],
            "similar_issues": [
                {"issue_id": 1, "subject": "类似工单A"},
                {"issue_id": 2, "subject": "类似工单B"},
            ],
        }
        fact = build_case_fact_from_brief(646220, _case_fact_record(result), _case_fact_run())
        self.assertEqual(fact["issue_id"], 646220)
        self.assertEqual(fact["subject"], "3572S-A16 VTS vts_ltp_test_arm_64 fail")
        self.assertTrue(fact["problem_summary"].startswith("VTS listmount04 fail"))
        self.assertNotIn("\n", fact["problem_summary"])
        self.assertEqual(fact["root_cause"], "内核 stable backport 改了错误码")
        self.assertIn("确认设备", fact["verification"])
        # AI 0-1 统一 ×100 入库（与提取器 0-100 同量纲）。
        self.assertEqual(fact["confidence"], 85.0)
        self.assertEqual(fact["source_quality"], "daily_brief_ai")
        self.assertEqual(len(fact["keywords"]), 2)
        # evidence 列统一包 dict；
        # per-run provenance 落在 evidence 内，不冒充 error_signature。
        self.assertEqual(
            fact["evidence"],
            {
                "daily_brief_evidence": result["evidence"],
                "daily_brief_run": {
                    "brief_date": "2026-09-15",
                    "run_id": "db_test",
                },
            },
        )
        # 无真实签名时留空（merge 保留已有签名）；provenance 占位符
        # 会覆盖已有真实 error_signature 并破坏签名聚合。
        self.assertEqual(fact["error_signature"], "")

    def test_minimal_result_does_not_crash(self):
        fact = build_case_fact_from_brief(
            1, _case_fact_record({"confidence": 0.3}), _case_fact_run()
        )
        self.assertEqual(fact["issue_id"], 1)
        self.assertEqual(fact["root_cause"], "")
        self.assertEqual(fact["keywords"], [])
        self.assertEqual(fact["confidence"], 30.0)

    def test_execution_status_never_becomes_redmine_status(self):
        """AI 执行状态（completed）不得写进知识库 status_name。"""
        fact = build_case_fact_from_brief(
            1, _case_fact_record({"confidence": 0.8, "problem_summary": "x"}), _case_fact_run()
        )
        self.assertEqual(fact["status_name"], "")
        self.assertNotEqual(fact["status_name"], "completed")

    def test_redmine_facts_come_from_extractor(self):
        """提供扫描库工单行时，Redmine 富字段来自 RedmineCaseExtractor。"""
        issue = {
            "issue_id": 646220,
            "subject": "RK3576 Android16 GTS fail",
            "status_name": "Feedback",
            "project_name": "Android TV",
            "assigned_to_name": "alice",
            "category": "GMS",
            "description": "RK3576 Android16 GTS failure",
        }
        result = {
            "problem_summary": "GTS 用例失败",
            "root_cause": "缺补丁",
            "suggested_solution": "打补丁",
            "confidence": 0.8,
        }
        fact = build_case_fact_from_brief(
            646220, _case_fact_record(result), _case_fact_run(), issue=issue
        )
        self.assertEqual(fact["status_name"], "Feedback")
        self.assertEqual(fact["project_name"], "Android TV")
        self.assertEqual(fact["assigned_to_name"], "alice")
        self.assertEqual(fact["chip_platform"], "RK3576")
        self.assertEqual(fact["android_version"], "Android16")
        # AI 结论覆盖结论性字段。
        self.assertEqual(fact["root_cause"], "缺补丁")


if __name__ == "__main__":
    unittest.main()
