import sqlite3
import unittest
from datetime import datetime, timezone
from pathlib import Path

from helpers import TestDirectory, load_main

load_main()
from sandbox_plugin_test.usage_store import DAY, HOUR, UsageStore
from sandbox_plugin_test.utils import (
    config_get,
    migrate_legacy_grouped_config,
    resolve_billing_rate,
)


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
            "file_settings": {"execution_history_days": 14},
            "tool_settings": {"prefer_e2b_for_code": False},
        }
        self.assertEqual(config_get(grouped, "user_daily_calls", 0), 12)
        self.assertEqual(config_get(grouped, "monthly_budget_usd", 0.0), 15.0)
        self.assertEqual(config_get(grouped, "timeout", 60), 90)
        self.assertEqual(config_get(grouped, "idle_pause_seconds", 600), 300)
        self.assertEqual(config_get(grouped, "execution_history_days", 30), 14)
        self.assertIs(config_get(grouped, "prefer_e2b_for_code", True), False)

        # 兼容旧版 advanced_settings 命名
        self.assertEqual(config_get({"advanced_settings": {"execution_history_days": 14}}, "execution_history_days", 30), 14)

        # 平铺配置自动迁入折叠分组并写回保存，迁完后可将分组改回默认值而不被旧平铺键覆盖
        class FakeSavableConfig(dict):
            def __init__(self, *args, **kwargs):
                super().__init__(*args, **kwargs)
                self.save_calls = 0

            def save_config(self):
                self.save_calls += 1

        migrated = FakeSavableConfig({
            "timeout": 120,
            "prefer_e2b_for_code": False,
            "max_output_length": 4000,
            "user_daily_calls": 8,
            "quota_settings": {"user_daily_calls": 0, "monthly_budget_usd": 0.0},
            "runtime_settings": {"timeout": 60, "max_running_sandboxes": 3},
            "file_settings": {"max_output_length": 2000},
            "tool_settings": {"prefer_e2b_for_code": True},
        })
        self.assertIs(migrate_legacy_grouped_config(migrated), True)
        self.assertEqual(migrated.save_calls, 1)
        self.assertEqual(migrated["runtime_settings"]["timeout"], 120)
        self.assertIs(migrated["tool_settings"]["prefer_e2b_for_code"], False)
        self.assertEqual(migrated["file_settings"]["max_output_length"], 4000)
        self.assertEqual(migrated["quota_settings"]["user_daily_calls"], 8)
        # 迁移后平铺兼容键已复位为默认值，用户在 UI 改回默认值时立即生效
        migrated["runtime_settings"]["timeout"] = 60
        self.assertEqual(config_get(migrated, "timeout", 60), 60)
        self.assertIs(migrate_legacy_grouped_config(migrated), False)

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
        self.assertEqual(resolve_billing_rate({"estimated_hourly_usd": 0.12}), ("custom", 0.12))
        self.assertEqual(
            resolve_billing_rate({"billing_preset": "off", "estimated_hourly_usd": 0.12}),
            ("off", 0.0),
        )
        self.config.update(billing_preset="off", estimated_hourly_usd=0.12, monthly_budget_usd=0.01)
        self.assertEqual(self.store.admit("u-off", "g-off"), "")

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
        # 写入 300 秒沙箱运行时长，最后一次调用有 10 秒落在统计截止时间之后。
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
            self.store.record(ts, "sess-1", key_ref, outcome, dur, True,
                              code_started=ts, code_duration=dur)

        overview = self.store.overview(now=now)
        day = overview["day"]
        week = overview["week"]

        self.assertAlmostEqual(day["exec_seconds"], 50.0)
        self.assertAlmostEqual(day["billed_seconds"], 300.0)
        self.assertAlmostEqual(day["idle_seconds"], 250.0)
        self.assertAlmostEqual(day["active_ratio"], 50 / 300)

        # 分位数与极值（排序后 [5, 10, 10, 15, 20]）
        self.assertAlmostEqual(day["min_seconds"], 5.0)
        self.assertAlmostEqual(day["p50_seconds"], 10.0)
        self.assertAlmostEqual(day["max_seconds"], 20.0)
        self.assertGreaterEqual(day["p95_seconds"], 15.0)

        # 滚动窗口包含首尾两个不完整的自然时间桶。
        self.assertEqual(len(day["trend"]), 25)
        self.assertEqual(len(week["trend"]), 8)
        self.assertAlmostEqual(sum(b["exec_seconds"] for b in day["trend"]), 50.0)
        self.assertAlmostEqual(sum(b["exec_seconds"] + b["idle_seconds"] for b in day["trend"]), 300.0)
        self.assertEqual(sum(b["success"] + b["timeout"] + b["failure"] for b in day["trend"]), 5)

        # 分 Key 统计与近期耗时序列
        self.assertEqual(len(day["keys"]), 2)
        self.assertEqual(sum(k["count"] for k in day["keys"]), 5)
        self.assertEqual(len(overview["recent"]), 5)
        self.assertAlmostEqual(overview["recent"][-1]["seconds"], 20.0)
        self.assertEqual(overview["recent"][-1]["result"], "failure")

    def test_rolling_window_counts_and_duration_clip_at_same_boundary(self):
        now = datetime(2026, 11, 5, 15, 30, tzinfo=timezone.utc).timestamp()
        boundary = now - DAY
        self.store.begin_runtime("box", "u", "g", boundary + 3600, now=boundary - 20)
        self.store.stop_runtime("box", now=boundary + 30)
        self.store.record(boundary - 10, "box", "k", "success", 20, True, boundary - 10, 20)
        self.store.record(boundary + 15, "box", "k", "failure", 30, True)
        day = self.store.overview(now)["day"]
        self.assertEqual(day["count"], 1)
        self.assertEqual(sum(bucket["failure"] for bucket in day["trend"]), 1)
        self.assertEqual(day["billed_seconds"], 30)
        self.assertEqual(day["exec_seconds"], 10)
        self.assertEqual(day["idle_seconds"], 20)

    def test_old_hourly_usage_and_history_survive_upgrade(self):
        now = datetime(2026, 11, 5, 15, 30, tzinfo=timezone.utc).timestamp()
        path = self.path.with_name("legacy.sqlite3")
        db = sqlite3.connect(path)
        try:
            with db:
                db.execute("CREATE TABLE hourly (hour INTEGER PRIMARY KEY, seconds REAL NOT NULL DEFAULT 0)")
                db.execute("CREATE TABLE history (id INTEGER PRIMARY KEY, started REAL NOT NULL, session TEXT NOT NULL, "
                           "key TEXT NOT NULL, result TEXT NOT NULL, duration REAL NOT NULL, reused INTEGER)")
                db.execute("INSERT INTO hourly VALUES (?, ?)", (int(now // HOUR) - 3, 120))
                db.execute("INSERT INTO history (started, session, key, result, duration, reused) "
                           "VALUES (?, 'old-session', 'old-key', 'success', 25, 1)", (now - 2 * HOUR,))
        finally:
            db.close()

        restored = UsageStore(path, self.config)
        self.addCleanup(restored.close)
        day = restored.overview(now)["day"]
        self.assertEqual(day["count"], 1)
        self.assertEqual(day["average_seconds"], 25)
        self.assertEqual(day["billed_seconds"], 120)
        self.assertEqual(day["exec_seconds"], 0)

    def test_runtime_allowance_reserves_inflight_and_stops_at_daily_and_monthly_limits(self):
        now = datetime(2026, 10, 31, 23, 59, 58, tzinfo=timezone.utc).timestamp()
        self.config.update(global_daily_runtime=5, billing_preset="custom", estimated_hourly_usd=3.6,
                           monthly_budget_usd=0.004)
        self.assertEqual(self.store.runtime_allowance("first", "u", "g", 600, (), now), (6, ""))
        self.assertEqual(self.store.runtime_allowance("second", "v", "g", 600,
                                                      (("u", "g", 6),), now), (2, ""))
        self.store.begin_runtime("first", "u", "g", now + 6, now=now)
        self.assertEqual(self.store.runtime_allowance("second", "v", "g", 600, (), now), (2, ""))
        self.assertIn("本月", self.store.runtime_allowance("third", "w", "g", 600,
                                                           (("v", "g", 2),), now)[1])
