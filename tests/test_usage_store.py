import unittest
from datetime import datetime, timezone
from pathlib import Path

from helpers import TestDirectory, load_main

load_main()
from sandbox_plugin_test.usage_store import DAY, UsageStore


class UsageStoreTests(unittest.TestCase):
    def setUp(self):
        directory = TestDirectory()
        self.addCleanup(directory.cleanup)
        self.path = Path(directory.name) / "management.sqlite3"
        self.config = {}
        self.store = UsageStore(self.path, self.config)
        self.addCleanup(self.store.close)

    def test_utc_quota_resets_but_cooldown_crosses_midnight(self):
        now = datetime(2026, 10, 31, 23, 59, 58, tzinfo=timezone.utc).timestamp()
        self.config.update(user_daily_calls=1, group_daily_calls=2, user_cooldown_seconds=5)
        self.assertEqual(self.store.admit("user-a", "chat-a", now), "")
        self.assertIn("个人调用次数", self.store.admit("user-a", "chat-a", now + 1))
        self.assertEqual(self.store.admit("user-b", "chat-a", now + 1), "")
        self.assertIn("群聊调用次数", self.store.admit("user-c", "chat-a", now + 1))
        self.assertIn("个人调用过于频繁", self.store.admit("user-a", "chat-a", now + 2))
        self.assertEqual(self.store.admit("user-a", "chat-a", now + 5), "")

    def test_runtime_persists_and_stops_at_pause_or_deadline(self):
        start = datetime(2026, 10, 31, 23, 59, 55, tzinfo=timezone.utc).timestamp()
        self.config.update(estimated_hourly_usd=3.6, monthly_budget_usd=0.01,
                           user_daily_runtime=10, group_daily_runtime=14, global_daily_runtime=16)
        self.store.begin_runtime("sandbox-a", "user-a", "chat-a", start + 20, now=start)
        self.store.stop_runtime("sandbox-a", now=start + 17)
        self.store.begin_runtime("sandbox-b", "user-b", "chat-b", start + 19, now=start + 17)

        restored = UsageStore(self.path, self.config)
        self.addCleanup(restored.close)
        overview = restored.overview(now=start + 25)
        self.assertEqual(overview["runtime_seconds"], 19)
        self.assertAlmostEqual(overview["estimated_month_usd"], 0.014)
        self.assertAlmostEqual(overview["estimated_total_usd"], 0.019)
        self.assertIn("个人运行时长", restored.admit("user-a", "chat-a", start + 25))
        self.assertIn("本月预估费用", restored.admit("user-c", "chat-c", start + 25))
        self.assertEqual(restored.admit("user-a", "chat-a", start + 32 * DAY), "")

    def test_history_retention_preserves_recent_anonymous_rows(self):
        self.config["execution_history_days"] = 7
        now = datetime(2026, 11, 1, tzinfo=timezone.utc).timestamp()
        for age in (8 * DAY, 6 * DAY, 100):
            self.store.record(now - age, "private-session", "key-fingerprint", "failure", 0.5, None)
        self.store.prune(now)
        restored = UsageStore(self.path, self.config)
        self.addCleanup(restored.close)
        self.assertEqual(restored.overview(now)["week"]["failure"], 2)
        rows = restored.db.execute("SELECT session, key FROM history").fetchall()
        self.assertEqual(len(rows), 2)
        self.assertEqual(len(set(rows)), 1)
        self.assertNotIn("private-session", str(rows))
        self.assertNotIn("key-fingerprint", str(rows))
