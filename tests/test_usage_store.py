import unittest
from datetime import datetime, timezone
from pathlib import Path

from helpers import TestDirectory, load_main

load_main()
from sandbox_plugin_test.usage_store import DAY, UsageStore
from sandbox_plugin_test.utils import config_get, resolve_billing_rate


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

    def test_nested_config_groups_and_legacy_flat_fallback(self):
        # 仅新版折叠分组生效
        grouped = {
            "quota_settings": {"user_daily_calls": 12, "monthly_budget_usd": 15.0},
            "runtime_settings": {"timeout": 90, "idle_pause_seconds": 300},
            "advanced_settings": {"execution_history_days": 14},
        }
        self.assertEqual(config_get(grouped, "user_daily_calls", 0), 12)
        self.assertEqual(config_get(grouped, "monthly_budget_usd", 0.0), 15.0)
        self.assertEqual(config_get(grouped, "timeout", 60), 90)
        self.assertEqual(config_get(grouped, "idle_pause_seconds", 600), 300)
        self.assertEqual(config_get(grouped, "execution_history_days", 30), 14)

        # 升级兼容：旧平铺配置在分组保持默认值时应被保留；分组被显式改离默认值后优先使用新分组
        upgraded = {
            "timeout": 120,
            "idle_pause_seconds": 900,
            "runtime_settings": {"timeout": 60, "idle_pause_seconds": 300},
        }
        self.assertEqual(config_get(upgraded, "timeout", 60), 120)
        self.assertEqual(config_get(upgraded, "idle_pause_seconds", 600), 300)

        # UsageStore 限流与预算同样识别新版嵌套分组
        now = datetime(2026, 11, 2, 10, 0, 0, tzinfo=timezone.utc).timestamp()
        self.config.clear()
        self.config.update({"quota_settings": {"user_daily_calls": 1}})
        self.assertEqual(self.store.admit("user-g", "chat-g", now), "")
        self.assertIn("个人调用次数", self.store.admit("user-g", "chat-g", now + 1))

    def test_billing_preset_resolution_and_custom_rate(self):
        self.assertEqual(resolve_billing_rate({"billing_preset": "e2b_2c4g"}), ("e2b_2c4g", 0.1656))
        self.assertEqual(resolve_billing_rate({"billing_preset": "e2b_2c512m"}), ("e2b_2c512m", 0.1089))
        self.assertEqual(resolve_billing_rate({"billing_preset": "off"}), ("off", 0.0))
        self.assertEqual(
            resolve_billing_rate({"billing_preset": "custom", "quota_settings": {"estimated_hourly_usd": 0.25}}),
            ("custom", 0.25),
        )
        # 兼容升级：旧根级 estimated_hourly_usd 在 billing_preset 为默认 off 时仍生效
        self.assertEqual(
            resolve_billing_rate({"billing_preset": "off", "estimated_hourly_usd": 0.12}),
            ("custom", 0.12),
        )

        start = datetime(2026, 11, 2, 12, 0, 0, tzinfo=timezone.utc).timestamp()
        self.config.clear()
        self.config.update({"billing_preset": "e2b_2c4g", "quota_settings": {"monthly_budget_usd": 20.0}})
        self.store.begin_runtime("sbx-preset", "u1", "c1", start + 7200, now=start)
        self.store.stop_runtime("sbx-preset", now=start + 3600)
        overview = self.store.overview(now=start + 3600)
        self.assertEqual(overview["billing_preset"], "e2b_2c4g")
        self.assertAlmostEqual(overview["hourly_usd"], 0.1656)
        self.assertAlmostEqual(overview["monthly_budget_usd"], 20.0)
        self.assertAlmostEqual(overview["estimated_today_usd"], 0.1656)
        self.assertAlmostEqual(overview["estimated_month_usd"], 0.1656)

    def test_overview_active_idle_ratio_percentiles_and_trend_buckets(self):
        now = datetime(2026, 11, 5, 15, 30, 0, tzinfo=timezone.utc).timestamp()
        # 写入 300 秒沙箱运行时长（覆盖当前小时），以及 5 次共 60 秒代码执行
        self.store.begin_runtime("sbx-ratio", "u1", "c1", now + 600, now=now - 300)
        self.store.stop_runtime("sbx-ratio", now=now)
        samples = [
            (now - 240, "key-a", "success", 5.0),
            (now - 180, "key-a", "success", 10.0),
            (now - 120, "key-a", "timeout", 15.0),
            (now - 60, "key-b", "success", 10.0),
            (now - 10, "key-b", "failure", 20.0),
        ]
        for ts, key_ref, outcome, dur in samples:
            self.store.record(ts, "sess-1", key_ref, outcome, dur, True)

        overview = self.store.overview(now=now)
        day = overview["day"]
        week = overview["week"]

        # 运行 60s / 总计费 300s => 空载 240s，代码占比 20%
        self.assertAlmostEqual(day["exec_seconds"], 60.0)
        self.assertAlmostEqual(day["billed_seconds"], 300.0)
        self.assertAlmostEqual(day["idle_seconds"], 240.0)
        self.assertAlmostEqual(day["active_ratio"], 0.2)

        # 分位数与极值（排序后 [5, 10, 10, 15, 20]）
        self.assertAlmostEqual(day["min_seconds"], 5.0)
        self.assertAlmostEqual(day["p50_seconds"], 10.0)
        self.assertAlmostEqual(day["max_seconds"], 20.0)
        self.assertGreaterEqual(day["p95_seconds"], 15.0)

        # 趋势分桶：24h 共 24 桶，7d 共 7 桶，且总计费与执行一致
        self.assertEqual(len(day["trend"]), 24)
        self.assertEqual(len(week["trend"]), 7)
        self.assertAlmostEqual(sum(b["exec_seconds"] for b in day["trend"]), 60.0)
        self.assertAlmostEqual(sum(b["exec_seconds"] + b["idle_seconds"] for b in day["trend"]), 300.0)
        self.assertEqual(sum(b["success"] + b["timeout"] + b["failure"] for b in day["trend"]), 5)

        # 分 Key 统计与近期耗时序列
        self.assertEqual(len(day["keys"]), 2)
        self.assertEqual(sum(k["count"] for k in day["keys"]), 5)
        self.assertEqual(len(overview["recent"]), 5)
        self.assertAlmostEqual(overview["recent"][-1]["seconds"], 20.0)
        self.assertEqual(overview["recent"][-1]["result"], "failure")
