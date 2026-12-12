"""Direct coverage of the existing AstrBot config persistence adapter."""
import importlib
import json
import unittest

from helpers import load_main

load_main()
adapter = importlib.import_module("sandbox_plugin_test.panel_config")


class Config(dict):
    saved = None

    def save_config(self):
        self.saved = json.loads(json.dumps(self))


class ConfigPanelTests(unittest.TestCase):
    def test_grouped_and_flat_legacy_options_keep_effective_value_and_other_fields(self):
        cfg = Config({"max_running_sandboxes": 5, "runtime_settings": {
            "max_running_sandboxes": 3, "unrelated": "untouched"
        }, "e2b_api_keys": ["TEST-ONLY"], "user_whitelist": ["100001"],
          "provider_settings": {"provider_accounts": [{"key": "OTHER-TEST-ONLY"}]}})
        before = adapter.public_settings(cfg)
        self.assertEqual(before["values"]["max_running_sandboxes"], 5)
        self.assertNotIn("TEST-ONLY", json.dumps(before))
        self.assertNotIn("100001", json.dumps(before))
        after = adapter.save_settings(cfg, {"max_running_sandboxes": 3}, before["revision"])
        self.assertEqual(after["values"]["max_running_sandboxes"], 3)
        self.assertEqual(cfg.saved["runtime_settings"]["unrelated"], "untouched")
        self.assertEqual(cfg.saved["max_running_sandboxes"], 3)
        self.assertEqual(cfg.saved["e2b_api_keys"], ["TEST-ONLY"])
        self.assertEqual(cfg.saved["provider_settings"], cfg["provider_settings"])

    def test_currency_and_access_roundtrip(self):
        cfg = Config()
        before = adapter.public_settings(cfg)
        fields = {"billing_preset": "custom", "estimated_hourly_usd": 0.17,
                  "monthly_budget_usd": 21.5, "enable_user_whitelist": False,
                  "sandbox_scope": "group_member"}
        after = adapter.save_settings(cfg, fields, before["revision"])
        self.assertEqual({k: after["values"][k] for k in fields}, fields)
        self.assertEqual(cfg.saved["estimated_hourly_usd"], 0.17)

    def test_unknown_invalid_and_stale_updates_do_not_save(self):
        cfg = Config({"user_whitelist": ["100001"]})
        before = adapter.public_settings(cfg)
        for changes in ({"user_whitelist": []}, {"max_running_sandboxes": True},
                        {"max_running_sandboxes": 21}, {"monthly_budget_usd": float("inf")},
                        {"sandbox_scope": "invalid"}, {}):
            with self.assertRaises(ValueError):
                adapter.save_settings(cfg, changes, before["revision"])
        cfg["sandbox_scope"] = "group_member"
        with self.assertRaises(adapter.StaleSettingsError):
            adapter.save_settings(cfg, {"sandbox_scope": "session"}, before["revision"])
        self.assertIsNone(cfg.saved)
        self.assertEqual(cfg["sandbox_scope"], "group_member")

    def test_persist_failure_reverts_only_audited_changes(self):
        class BrokenConfig(Config):
            def save_config(self):
                raise OSError("not writable")

        cfg = BrokenConfig({"runtime_settings": {"max_running_sandboxes": 4}, "untouched": "yes"})
        old = adapter.public_settings(cfg)
        with self.assertRaises(OSError):
            adapter.save_settings(cfg, {"max_running_sandboxes": 6, "billing_preset": "off"}, old["revision"])
        self.assertEqual(cfg, {"runtime_settings": {"max_running_sandboxes": 4}, "untouched": "yes"})

    def test_plain_mapping_cannot_pretend_to_persist(self):
        cfg = {}
        snapshot = adapter.public_settings(cfg)
        self.assertFalse(snapshot["editable"])
        with self.assertRaises(NotImplementedError):
            adapter.save_settings(cfg, {"max_running_sandboxes": 2}, snapshot["revision"])
