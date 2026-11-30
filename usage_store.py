"""本地执行历史、运行与空载时长统计与用量管控；绝不保存原始代码与聊天内容。"""

import hashlib
import hmac
import math
import secrets
import sqlite3
import time
from datetime import datetime, timezone

from .utils import config_get, resolve_billing_rate

HOUR = 3600
DAY = 86400

LIMITS = (
    ("user_daily_calls", "user", "calls", "今日个人调用次数已达上限。"),
    ("group_daily_calls", "group", "calls", "今日群聊调用次数已达上限。"),
    ("user_daily_runtime", "user", "seconds", "今日个人运行时长已达上限。"),
    ("group_daily_runtime", "group", "seconds", "今日群聊运行时长已达上限。"),
    ("global_daily_runtime", "global", "seconds", "今日全局运行时长已达上限。"),
    ("user_cooldown_seconds", "user", "cooldown", "个人调用过于频繁，请稍后再试。"),
    ("group_cooldown_seconds", "group", "cooldown", "群聊调用过于频繁，请稍后再试。"),
    ("monthly_budget_usd", "global", "budget", "本月预估费用已达上限。"),
)


class UsageLimitReached(Exception):
    pass


def nonnegative(value):
    if isinstance(value, bool):
        return 0
    try:
        number = float(value)
    except (TypeError, ValueError, OverflowError):
        return 0
    return number if math.isfinite(number) and number > 0 else 0


def _percentile(sorted_values, pct):
    if not sorted_values:
        return None
    idx = min(len(sorted_values) - 1, max(0, math.ceil(len(sorted_values) * pct) - 1))
    return round(float(sorted_values[idx]), 3)


class UsageStore:
    def __init__(self, path, config):
        self.config = config
        path.parent.mkdir(parents=True, exist_ok=True)
        self.db = sqlite3.connect(path)
        try:
            self.db.executescript("""
                CREATE TABLE IF NOT EXISTS settings (name TEXT PRIMARY KEY, value TEXT NOT NULL);
                CREATE TABLE IF NOT EXISTS keys (id TEXT PRIMARY KEY);
                CREATE TABLE IF NOT EXISTS groups (
                    id TEXT PRIMARY KEY, scope TEXT NOT NULL, admission TEXT NOT NULL,
                    epoch INTEGER NOT NULL
                );
                CREATE TABLE IF NOT EXISTS known_groups (
                    id TEXT PRIMARY KEY, seen REAL NOT NULL
                );
                CREATE TABLE IF NOT EXISTS history (
                    id INTEGER PRIMARY KEY, started REAL NOT NULL, session TEXT NOT NULL,
                    key TEXT NOT NULL, result TEXT NOT NULL, duration REAL NOT NULL,
                    reused INTEGER
                );
                CREATE INDEX IF NOT EXISTS history_started ON history(started);
                CREATE TABLE IF NOT EXISTS running (
                    session TEXT PRIMARY KEY, started REAL NOT NULL, deadline REAL NOT NULL,
                    user TEXT NOT NULL, chat_group TEXT NOT NULL
                );
                CREATE TABLE IF NOT EXISTS daily (
                    day INTEGER NOT NULL, kind TEXT NOT NULL, id TEXT NOT NULL,
                    calls INTEGER NOT NULL DEFAULT 0, seconds REAL NOT NULL DEFAULT 0,
                    PRIMARY KEY (day, kind, id)
                );
                CREATE TABLE IF NOT EXISTS hourly (
                    hour INTEGER PRIMARY KEY,
                    seconds REAL NOT NULL DEFAULT 0
                );
                CREATE TABLE IF NOT EXISTS last_call (
                    kind TEXT NOT NULL, id TEXT NOT NULL, at REAL NOT NULL,
                    PRIMARY KEY (kind, id)
                );
                CREATE TABLE IF NOT EXISTS lifetime (
                    id INTEGER PRIMARY KEY CHECK (id = 1), seconds REAL NOT NULL
                );
                INSERT OR IGNORE INTO lifetime VALUES (1, 0);
            """)
            with self.db:
                self.db.execute("INSERT OR IGNORE INTO settings VALUES ('salt', ?)", (secrets.token_hex(32),))
            self.salt = bytes.fromhex(self.setting("salt"))
        except BaseException:
            self.close()
            raise

    def close(self):
        self.db.close()

    def setting(self, key, default=""):
        row = self.db.execute("SELECT value FROM settings WHERE name = ?", (key,)).fetchone()
        return row[0] if row else default

    def set_setting(self, key, value):
        self.db.execute("INSERT OR REPLACE INTO settings VALUES (?, ?)", (key, str(value)))

    def ref(self, kind, value):
        if not value:
            return ""
        return hmac.new(self.salt, f"{kind}\0{value}".encode(), hashlib.sha256).hexdigest()

    @property
    def installation_id(self):
        return self.ref("installation", "e2b")

    def retired_keys(self):
        return {row[0] for row in self.db.execute("SELECT id FROM keys")}

    def set_retired(self, key_id, retired):
        with self.db:
            if retired:
                self.db.execute("INSERT OR IGNORE INTO keys VALUES (?)", (key_id,))
            else:
                self.db.execute("DELETE FROM keys WHERE id = ?", (key_id,))

    def load_groups(self, default_scope):
        with self.db:
            previous = self.setting("default_scope", default_scope)
            if previous != default_scope:
                self.set_setting("default_epoch", self.next_epoch())
            self.set_setting("default_scope", default_scope)
        return {
            group: (scope, admission, epoch)
            for group, scope, admission, epoch in self.db.execute("SELECT * FROM groups")
        }, int(self.setting("default_epoch", "0"))

    def next_epoch(self):
        epoch = int(self.setting("scope_epoch", "0")) + 1
        self.set_setting("scope_epoch", epoch)
        return epoch

    def set_group(self, group, scope, admission, epoch, changed_scope):
        with self.db:
            if changed_scope:
                epoch = self.next_epoch()
            self.db.execute("INSERT OR REPLACE INTO groups VALUES (?, ?, ?, ?)",
                            (group, scope, admission, epoch))
        return epoch

    def load_known_groups(self, limit=200):
        rows = self.db.execute(
            "SELECT id FROM known_groups ORDER BY seen DESC LIMIT ?",
            (limit,),
        ).fetchall()
        return [row[0] for row in rows]

    def remember_group(self, group, now=None, limit=200):
        if not group:
            return
        now = time.time() if now is None else now
        with self.db:
            self.db.execute("INSERT OR REPLACE INTO known_groups VALUES (?, ?)", (group, now))
            self.db.execute(
                "DELETE FROM known_groups WHERE id NOT IN "
                "(SELECT id FROM known_groups ORDER BY seen DESC LIMIT ?)",
                (limit,),
            )

    @property
    def billing_preset(self):
        return resolve_billing_rate(self.config)[0]

    @property
    def rate(self):
        return resolve_billing_rate(self.config)[1]

    @property
    def history_retention_days(self):
        value = nonnegative(config_get(self.config, "execution_history_days", 30))
        return int(max(7, min(365, value)))

    def prune(self, now=None):
        now = time.time() if now is None else now
        longest_cooldown = max(nonnegative(config_get(self.config, name)) for name, _, metric, _ in LIMITS
                               if metric == "cooldown")
        with self.db:
            self._checkpoint(now)
            self.db.execute("DELETE FROM history WHERE started < ?", (now - DAY * self.history_retention_days,))
            self.db.execute("DELETE FROM daily WHERE day < ?", (int(now // DAY) - 32,))
            self.db.execute("DELETE FROM hourly WHERE hour < ?", (int(now // HOUR) - 8 * 24,))
            self.db.execute("DELETE FROM last_call WHERE at < ?", (now - max(DAY, longest_cooldown),))

    def _checkpoint(self, now, session=None, stop=False):
        query = "SELECT session, started, deadline, user, chat_group FROM running"
        rows = self.db.execute(query + " WHERE session = ?", (session,)) if session is not None else self.db.execute(query)
        for ref, start, deadline, user, group in rows.fetchall():
            end = min(now, deadline)
            if end > start:
                self.db.execute("UPDATE lifetime SET seconds = seconds + ? WHERE id = 1", (end - start,))
                # 按 UTC 日期拆分计费时长，用于日上限和月度预算核对
                for day in range(int(max(start, now - 33 * DAY) // DAY), int(end // DAY) + 1):
                    seconds = min(end, (day + 1) * DAY) - max(start, day * DAY)
                    if seconds > 0:
                        self.db.executemany("""
                            INSERT INTO daily (day, kind, id, seconds) VALUES (?, ?, ?, ?)
                            ON CONFLICT (day, kind, id) DO UPDATE SET seconds = seconds + excluded.seconds
                        """, [(day, kind, value, seconds) for kind, value in self._subjects(user, group)])
                # 按小时拆分近 8 天计费时长，用于计算运行与空载时间比
                for hour in range(int(max(start, now - 8 * DAY) // HOUR), int(end // HOUR) + 1):
                    seconds = min(end, (hour + 1) * HOUR) - max(start, hour * HOUR)
                    if seconds > 0:
                        self.db.execute("""
                            INSERT INTO hourly (hour, seconds) VALUES (?, ?)
                            ON CONFLICT (hour) DO UPDATE SET seconds = seconds + excluded.seconds
                        """, (hour, seconds))
            if stop or now >= deadline:
                self.db.execute("DELETE FROM running WHERE session = ?", (ref,))
            elif end > start:
                self.db.execute("UPDATE running SET started = ? WHERE session = ?", (end, ref))

    def begin_runtime(self, session, user, group, deadline, now=None):
        now = time.time() if now is None else now
        ref = self.ref("session", session)
        with self.db:
            previous = self.db.execute("SELECT started FROM running WHERE session = ?", (ref,)).fetchone()
            if previous is not None:
                now = max(now, previous[0])
            self._checkpoint(now, session=ref, stop=True)
            self.db.execute("INSERT INTO running VALUES (?, ?, ?, ?, ?)", (ref, now, deadline, user, group))

    def stop_runtime(self, session, now=None):
        with self.db:
            self._checkpoint(time.time() if now is None else now, session=self.ref("session", session), stop=True)

    def observe_running(self, session, deadline, now):
        ref = self.ref("session", session)
        with self.db:
            self._checkpoint(now, session=ref)
            self.db.execute("""
                INSERT INTO running VALUES (?, ?, ?, '', '')
                ON CONFLICT (session) DO UPDATE SET deadline = excluded.deadline
            """, (ref, now, deadline))

    @staticmethod
    def _subjects(user, group):
        return [(kind, value) for kind, value in (("global", "*"), ("user", user), ("group", group)) if value]

    @staticmethod
    def _month_start(now):
        return int(datetime.fromtimestamp(now, timezone.utc).replace(
            day=1, hour=0, minute=0, second=0, microsecond=0).timestamp() // DAY)

    def _check_limits(self, now, day, subjects, runtime_only=False):
        for setting, kind, metric, message in LIMITS:
            limit = nonnegative(config_get(self.config, setting))
            if not limit or kind not in subjects:
                continue
            if runtime_only and metric not in ("seconds", "budget"):
                continue
            identity = subjects[kind]
            if metric == "cooldown":
                row = self.db.execute("SELECT at FROM last_call WHERE kind = ? AND id = ?",
                                      (kind, identity)).fetchone()
                exceeded = row is not None and now - row[0] < limit
            elif metric == "budget":
                if not self.rate:
                    return "请先设置费用规格预设或每小时费用，再启用月度预算。"
                seconds, = self.db.execute("SELECT COALESCE(SUM(seconds), 0) FROM daily "
                                           "WHERE kind = 'global' AND day >= ? AND day <= ?",
                                           (self._month_start(now), day)).fetchone()
                exceeded = seconds * self.rate / 3600 >= limit
            else:
                row = self.db.execute("SELECT calls, seconds FROM daily WHERE day = ? AND kind = ? AND id = ?",
                                      (day, kind, identity)).fetchone()
                exceeded = row is not None and row[1 if metric == "seconds" else 0] >= limit
            if exceeded:
                return message
        return ""

    def check_admit(self, user, group, now=None):
        """只读预检全部用量与冷却上限，不扣减调用次数、不写入冷却时间。"""
        now = time.time() if now is None else now
        day = int(now // DAY)
        subjects = self._subjects(user, group)
        with self.db:
            self._checkpoint(now)
            return self._check_limits(now, day, dict(subjects))

    def commit_admit(self, user, group, now=None):
        """在确认通过前置校验与持久化后正式扣减调用次数并记录冷却时间。"""
        now = time.time() if now is None else now
        day = int(now // DAY)
        subjects = self._subjects(user, group)
        with self.db:
            self.db.executemany("""
                INSERT INTO daily (day, kind, id, calls) VALUES (?, ?, ?, 1)
                ON CONFLICT (day, kind, id) DO UPDATE SET calls = calls + 1
            """, [(day, kind, identity) for kind, identity in subjects])
            self.db.executemany("INSERT OR REPLACE INTO last_call VALUES (?, ?, ?)",
                                [(kind, identity, now) for kind, identity in subjects if kind != "global"])

    def admit(self, user, group, now=None):
        now = time.time() if now is None else now
        day = int(now // DAY)
        subjects = self._subjects(user, group)
        # 同步事务检查并入账：不同异步会话无法同时穿过同一剩余调用/冷却配额。
        with self.db:
            self._checkpoint(now)
            denied = self._check_limits(now, day, dict(subjects))
            if denied:
                return denied
            self.db.executemany("""
                INSERT INTO daily (day, kind, id, calls) VALUES (?, ?, ?, 1)
                ON CONFLICT (day, kind, id) DO UPDATE SET calls = calls + 1
            """, [(day, kind, identity) for kind, identity in subjects])
            self.db.executemany("INSERT OR REPLACE INTO last_call VALUES (?, ?, ?)",
                                [(kind, identity, now) for kind, identity in subjects if kind != "global"])
        return ""

    def runtime_limit(self, user, group):
        now = time.time()
        with self.db:
            self._checkpoint(now)
            return self._check_limits(now, int(now // DAY), dict(self._subjects(user, group)), runtime_only=True)

    def record(self, started, session, key_id, result, duration, reused):
        with self.db:
            self.db.execute("INSERT INTO history (started, session, key, result, duration, reused) VALUES (?, ?, ?, ?, ?, ?)",
                            (started, self.ref("history", session)[:24], self.ref("key", key_id),
                             result, max(0, duration), reused))

    def _build_window_stats(self, now, window_seconds, bucket_size, bucket_count, billed_map, active_spans):
        count, success, failure, timeout, average, reused, activated = self.db.execute("""
            SELECT COUNT(*), COUNT(CASE WHEN result = 'success' THEN 1 END),
                COUNT(CASE WHEN result = 'failure' THEN 1 END),
                COUNT(CASE WHEN result = 'timeout' THEN 1 END), AVG(duration), SUM(reused), COUNT(reused)
            FROM history WHERE started >= ? AND started <= ?
        """, (now - window_seconds, now)).fetchone()

        durations = [
            float(row[0]) for row in self.db.execute(
                "SELECT duration FROM history WHERE started >= ? AND started <= ? ORDER BY duration ASC",
                (now - window_seconds, now),
            ).fetchall()
        ]
        key_rows = self.db.execute("""
            SELECT key, COUNT(*),
                COUNT(CASE WHEN result = 'success' THEN 1 END),
                COUNT(CASE WHEN result = 'failure' THEN 1 END),
                COUNT(CASE WHEN result = 'timeout' THEN 1 END)
            FROM history WHERE started >= ? AND started <= ? AND key != ''
            GROUP BY key ORDER BY COUNT(*) DESC, key ASC
        """, (now - window_seconds, now)).fetchall()

        cur_bucket = int(now // bucket_size)
        first_bucket = cur_bucket - bucket_count + 1
        bucket_hist = {
            b: {"success": 0, "timeout": 0, "failure": 0, "exec": 0.0}
            for b in range(first_bucket, cur_bucket + 1)
        }
        for ts, res, dur in self.db.execute(
            "SELECT started, result, duration FROM history WHERE started >= ? AND started <= ?",
            (first_bucket * bucket_size, now),
        ).fetchall():
            b = int(ts // bucket_size)
            slot = bucket_hist.get(b)
            if slot is None:
                continue
            if res in ("success", "timeout", "failure"):
                slot[res] += 1
            slot["exec"] += max(0.0, float(dur))

        trend = []
        total_exec = 0.0
        total_billed = 0.0
        for b in range(first_bucket, cur_bucket + 1):
            b_start = b * bucket_size
            b_end = (b + 1) * bucket_size
            live_sec = 0.0
            for span_start, span_end in active_spans:
                overlap = min(span_end, b_end) - max(span_start, b_start)
                if overlap > 0:
                    live_sec += overlap
            slot = bucket_hist[b]
            exec_sec = slot["exec"]
            billed_sec = max(exec_sec, float(billed_map.get(b, 0.0)) + live_sec)
            idle_sec = max(0.0, billed_sec - exec_sec)
            total_exec += exec_sec
            total_billed += billed_sec
            trend.append({
                "ts": b_start,
                "success": slot["success"],
                "timeout": slot["timeout"],
                "failure": slot["failure"],
                "exec_seconds": round(exec_sec, 2),
                "idle_seconds": round(idle_sec, 2),
            })

        total_idle = max(0.0, total_billed - total_exec)
        return {
            "count": count,
            "success": success,
            "failure": failure,
            "timeout": timeout,
            "average_seconds": average,
            "success_rate": success / count if count else None,
            "reuse_rate": (reused or 0) / activated if activated else None,
            "p50_seconds": _percentile(durations, 0.5),
            "p95_seconds": _percentile(durations, 0.95),
            "min_seconds": round(durations[0], 3) if durations else None,
            "max_seconds": round(durations[-1], 3) if durations else None,
            "exec_seconds": round(total_exec, 2),
            "billed_seconds": round(total_billed, 2),
            "idle_seconds": round(total_idle, 2),
            "active_ratio": (total_exec / total_billed) if total_billed > 0 else None,
            "trend": trend,
            "keys": [
                {"key_ref": k, "count": c, "success": s, "failure": f, "timeout": t}
                for k, c, s, f, t in key_rows
            ],
        }

    def overview(self, now=None):
        now = time.time() if now is None else now
        cur_day = int(now // DAY)
        cur_hour = int(now // HOUR)
        month_start_day = self._month_start(now)

        active_spans = []
        active_total = 0.0
        active_month = 0.0
        active_today = 0.0
        month_start_ts = month_start_day * DAY
        today_start_ts = cur_day * DAY
        for start, deadline in self.db.execute("SELECT started, deadline FROM running").fetchall():
            end = min(deadline, now)
            if end > start:
                active_spans.append((start, end))
                active_total += end - start
                if end > month_start_ts:
                    active_month += end - max(start, month_start_ts)
                if end > today_start_ts:
                    active_today += end - max(start, today_start_ts)

        hourly_billed = {
            h: sec for h, sec in self.db.execute(
                "SELECT hour, seconds FROM hourly WHERE hour >= ? AND hour <= ?",
                (cur_hour - 23, cur_hour),
            ).fetchall()
        }
        daily_billed = {
            d: sec for d, sec in self.db.execute(
                "SELECT day, seconds FROM daily WHERE kind = 'global' AND day >= ? AND day <= ?",
                (cur_day - 6, cur_day),
            ).fetchall()
        }

        result = {
            "day": self._build_window_stats(now, DAY, HOUR, 24, hourly_billed, active_spans),
            "week": self._build_window_stats(now, 7 * DAY, DAY, 7, daily_billed, active_spans),
        }

        recent_rows = self.db.execute(
            "SELECT started, duration, result, key FROM history ORDER BY started DESC, id DESC LIMIT 20"
        ).fetchall()
        result["recent"] = [
            {"started": ts, "seconds": round(float(dur), 2), "result": res, "key_ref": k}
            for ts, dur, res, k in reversed(recent_rows)
        ]

        lifetime, = self.db.execute("SELECT seconds FROM lifetime WHERE id = 1").fetchone()
        month_stored, = self.db.execute(
            "SELECT COALESCE(SUM(seconds), 0) FROM daily WHERE kind = 'global' AND day >= ? AND day <= ?",
            (month_start_day, cur_day),
        ).fetchone()
        today_stored = float(daily_billed.get(cur_day, 0.0))

        preset, rate = resolve_billing_rate(self.config)
        budget = nonnegative(config_get(self.config, "monthly_budget_usd"))
        total_rt = lifetime + active_total
        month_rt = month_stored + active_month
        today_rt = today_stored + active_today

        result["runtime_seconds"] = total_rt
        result["month_runtime_seconds"] = month_rt
        result["today_runtime_seconds"] = today_rt
        result["hourly_usd"] = rate
        result["billing_preset"] = preset
        result["monthly_budget_usd"] = budget
        result["estimated_total_usd"] = total_rt * rate / 3600 if rate else None
        result["estimated_month_usd"] = month_rt * rate / 3600 if rate else None
        result["estimated_today_usd"] = today_rt * rate / 3600 if rate else None
        return result

    def history(self, session, key, result, page):
        conditions = ["started >= ?"]
        params = [time.time() - DAY * self.history_retention_days]
        for column, value in (("session", session), ("key", key), ("result", result)):
            if value:
                conditions.append(f"{column} = ?")
                params.append(value)
        where = " AND ".join(conditions)
        rows = self.db.execute("SELECT started, session, key, result, duration, reused FROM history "
                               f"WHERE {where} ORDER BY started DESC, id DESC LIMIT 21 OFFSET ?",
                               (*params, page * 20)).fetchall()
        keys = self.db.execute("SELECT DISTINCT key FROM history WHERE started >= ? AND key != '' ORDER BY key",
                               (params[0],)).fetchall()
        return rows[:20], len(rows) > 20, [key for key, in keys]
