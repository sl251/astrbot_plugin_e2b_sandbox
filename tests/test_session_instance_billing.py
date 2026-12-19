"""Instance billing DTO tests; no cloud calls or real credentials."""
import time
import unittest
from pathlib import Path

from helpers import TestDirectory, load_main

load_main()
from sandbox_plugin_test.usage_store import DAY, UsageStore


class InstanceBillingTests(unittest.TestCase):
    def setUp(self):
        temp = TestDirectory()
        self.addCleanup(temp.cleanup)
        self.store = UsageStore(Path(temp.name) / "usage.sqlite3", {})
        self.addCleanup(self.store.close)
        self.now = time.time()

    def test_only_current_instance_and_rolling_window_count(self):
        now = self.now
        session = 'test:GroupMessage:00001'
        ref = self.store.ref('session', session)
        old = now - 7 * DAY
        self.store.db.executemany(
            "INSERT INTO runtime_spans VALUES (?, ?, ?)",
            [(ref, old - 40, old + 30), (ref, now - 180, now - 150),
             (ref, now - 100, now - 60)],
        )
        self.store.db.execute("INSERT INTO running VALUES (?, ?, ?, ?, ?)",
                              (ref, now - 60, now - 30, 'test-user', 'test-group'))
        self.assertEqual(self.store.instance_billed_seconds({session: now - 90}, now), {session: 60})
        self.assertEqual(self.store.instance_billed_seconds({session: old - 60}, now), {session: 130})
        # Pure read: do not checkpoint or change the interval accounting.
        self.assertEqual(self.store.db.execute("SELECT COUNT(*) FROM running").fetchone()[0], 1)

    def test_missing_creation_and_no_existing_usage_remain_unreported(self):
        self.assertEqual(self.store.instance_billed_seconds(
            {"missing": 0, "not recorded": self.now - 100, "future": self.now + 100}, self.now), {})

    def test_many_sessions_across_sqlite_batches(self):
        now = self.now
        sessions = {f'session-{i}': now - 100 for i in range(1001)}
        target = 'session-1000'
        self.store.db.execute("INSERT INTO runtime_spans VALUES (?, ?, ?)",
                              (self.store.ref('session', target), now - 30, now - 15))
        self.assertEqual(self.store.instance_billed_seconds(sessions, now), {target: 15})


if __name__ == '__main__':
    unittest.main()
