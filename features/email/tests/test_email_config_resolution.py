"""resolve_email_config 合并规则测试：全局默认 + 兼容兜底 + owner 覆盖。"""

from __future__ import annotations

import json
import tempfile
import unittest
from pathlib import Path
from unittest import mock


def _manager(runtime: dict):
    mgr = mock.MagicMock()
    mgr.get_runtime_config.return_value = runtime
    return mgr


class ResolveEmailConfigTests(unittest.TestCase):
    def test_owner_static_defaults_do_not_override_global_smtp(self):
        from features.email.config import resolve_email_config
        from foundation.config import ConfigManager

        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            manager = ConfigManager(project_root=root)
            manager.config_path = str(root / "static.json")
            manager.runtime_config_path = str(root / "owner.json")
            Path(manager.config_path).write_text(json.dumps({
                "redmine_dashboard": {"email": {"smtp_host": "", "smtp_port": 465, "use_ssl": True}},
            }))
            global_config = {"smtp": {
                "smtp_host": "global.host", "smtp_port": 587, "use_ssl": False,
            }}
            with mock.patch("foundation.config.config_manager.load_config", return_value=global_config):
                resolved = resolve_email_config(manager)
                self.assertEqual(resolved["smtp_port"], 587)
                self.assertFalse(resolved["use_ssl"])
                Path(manager.runtime_config_path).write_text(json.dumps({
                    "redmine_dashboard": {"email": {"smtp_port": 2525}},
                }))
                self.assertEqual(resolve_email_config(manager)["smtp_port"], 2525)

    def test_owner_cannot_override_global_disabled_flag(self):
        from features.email.config import resolve_email_config

        owner = _manager({"redmine_dashboard": {"email": {"enabled": True}}})
        with mock.patch("foundation.config.config_manager.load_config", return_value={
            "smtp": {"enabled": False},
        }):
            self.assertFalse(resolve_email_config(owner)["enabled"])

    def test_owner_only_config_still_works(self):
        from features.email.service import resolve_email_config

        manager = _manager({"redmine_dashboard": {"email": {"smtp_host": "owner.host"}}})
        with mock.patch(
            "foundation.config.config_manager.load_config", return_value={}
        ):
            cfg = resolve_email_config(manager)
        self.assertEqual(cfg["smtp_host"], "owner.host")

    def test_global_default_used_without_manager(self):
        from features.email.service import resolve_email_config

        global_config = {
            "smtp": {"smtp_host": "global.host", "smtp_port": 465}
        }
        with mock.patch(
            "foundation.config.config_manager.load_config", return_value=global_config
        ):
            cfg = resolve_email_config(None)
        self.assertEqual(cfg["smtp_host"], "global.host")

    def test_owner_overrides_global_only_where_non_empty(self):
        from features.email.service import resolve_email_config

        global_config = {
            "smtp": {
                "smtp_host": "global.host", "smtp_port": 465, "username": "ops@x.com",
            }
        }
        manager = _manager({"redmine_dashboard": {"email": {"smtp_host": "owner.host"}}})
        with mock.patch(
            "foundation.config.config_manager.load_config", return_value=global_config
        ):
            cfg = resolve_email_config(manager)
        self.assertEqual(cfg["smtp_host"], "owner.host")       # owner 覆盖
        self.assertEqual(cfg["smtp_port"], 465)                 # 全局补齐
        self.assertEqual(cfg["username"], "ops@x.com")          # 全局补齐

    def test_empty_owner_fields_do_not_shadow_global(self):
        from features.email.service import resolve_email_config

        global_config = {
            "smtp": {"smtp_host": "global.host", "username": "ops@x.com"}
        }
        manager = _manager({"redmine_dashboard": {"email": {"smtp_host": "", "username": ""}}})
        with mock.patch(
            "foundation.config.config_manager.load_config", return_value=global_config
        ):
            cfg = resolve_email_config(manager)
        self.assertEqual(cfg["smtp_host"], "global.host")
        self.assertEqual(cfg["username"], "ops@x.com")

    def test_broken_manager_fail_safe_to_global(self):
        from features.email.service import resolve_email_config

        manager = mock.MagicMock()
        manager.get_runtime_config.side_effect = RuntimeError("boom")
        global_config = {"smtp": {"smtp_host": "global.host"}}
        with mock.patch(
            "foundation.config.config_manager.load_config", return_value=global_config
        ):
            cfg = resolve_email_config(manager)
        self.assertEqual(cfg["smtp_host"], "global.host")

    def test_legacy_global_redmine_dashboard_email_fallback_and_smtp_override(self):
        from features.email.config import resolve_email_config

        legacy_only = {
            "redmine_dashboard": {
                "email": {"smtp_host": "legacy.host", "smtp_port": 465, "enabled": False}
            }
        }
        with mock.patch(
            "foundation.config.config_manager.load_config", return_value=legacy_only
        ):
            cfg = resolve_email_config(None)
        self.assertEqual(cfg["smtp_host"], "legacy.host")
        self.assertFalse(cfg["enabled"])

        both = {
            "redmine_dashboard": {
                "email": {"smtp_host": "legacy.host", "username": "legacy@x.com", "enabled": False}
            },
            "smtp": {"smtp_host": "canonical.host", "enabled": True},
        }
        with mock.patch(
            "foundation.config.config_manager.load_config", return_value=both
        ):
            cfg = resolve_email_config(None)
        self.assertEqual(cfg["smtp_host"], "canonical.host")
        self.assertEqual(cfg["username"], "legacy@x.com")
        self.assertTrue(cfg["enabled"])

    def test_owner_canonical_smtp_overrides_legacy_owner_redmine_email(self):
        from features.email.config import resolve_email_config

        global_config = {"smtp": {"smtp_host": "global.host", "smtp_port": 465}}
        owner = _manager({
            "redmine_dashboard": {
                "email": {"smtp_host": "legacy-owner.host", "username": "legacy@owner.com"}
            },
            "smtp": {"smtp_host": "canonical-owner.host", "smtp_port": 587},
        })
        with mock.patch(
            "foundation.config.config_manager.load_config", return_value=global_config
        ):
            cfg = resolve_email_config(owner)
        self.assertEqual(cfg["smtp_host"], "canonical-owner.host")
        self.assertEqual(cfg["smtp_port"], 587)
        self.assertEqual(cfg["username"], "legacy@owner.com")


if __name__ == "__main__":
    unittest.main()
