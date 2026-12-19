"""本地执行历史、运行与空载时长统计与用量管控；绝不保存原始代码与聊天内容。"""

import base64
import hashlib
import hmac
import json
import math
import secrets
import sqlite3
import time
from collections import defaultdict
from datetime import datetime, timedelta, timezone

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
                CREATE TABLE IF NOT EXISTS runtime_spans (
                    session TEXT NOT NULL, started REAL NOT NULL, ended REAL NOT NULL,
                    PRIMARY KEY (session, ended)
                );
                CREATE INDEX IF NOT EXISTS runtime_spans_ended ON runtime_spans(ended);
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
                    hour INTEGER PRIMARY KEY, seconds REAL NOT NULL DEFAULT 0
                );
                CREATE TABLE IF NOT EXISTS last_call (
                    kind TEXT NOT NULL, id TEXT NOT NULL, at REAL NOT NULL,
                    PRIMARY KEY (kind, id)
                );
                CREATE TABLE IF NOT EXISTS lifetime (
                    id INTEGER PRIMARY KEY CHECK (id = 1), seconds REAL NOT NULL
                );
                CREATE TABLE IF NOT EXISTS provider_states (
                    provider_id TEXT PRIMARY KEY,
                    state TEXT NOT NULL DEFAULT 'enabled',
                    updated_at REAL NOT NULL DEFAULT 0
                );
                CREATE TABLE IF NOT EXISTS provider_accounts (
                    account_id TEXT PRIMARY KEY,
                    provider_id TEXT NOT NULL,
                    alias TEXT NOT NULL DEFAULT '',
                    state TEXT NOT NULL DEFAULT 'enabled',
                    priority INTEGER NOT NULL DEFAULT 100,
                    lane TEXT NOT NULL DEFAULT 'free',
                    options_json TEXT NOT NULL DEFAULT '{}',
                    billing_mode TEXT NOT NULL DEFAULT 'free_tier',
                    manual_remaining_usd REAL,
                    manual_calibrated_at REAL,
                    last_checked_at REAL,
                    last_check_ok INTEGER,
                    last_check_error TEXT NOT NULL DEFAULT '',
                    last_quota_json TEXT NOT NULL DEFAULT '{}',
                    created_at REAL NOT NULL DEFAULT 0,
                    updated_at REAL NOT NULL DEFAULT 0
                );
                CREATE TABLE IF NOT EXISTS account_credentials (
                    cred_id TEXT PRIMARY KEY,
                    account_id TEXT NOT NULL,
                    secret_enc TEXT NOT NULL DEFAULT '',
                    fingerprint TEXT NOT NULL,
                    alias TEXT NOT NULL DEFAULT '',
                    retired INTEGER NOT NULL DEFAULT 0,
                    cooldown_until REAL NOT NULL DEFAULT 0,
                    created_at REAL NOT NULL DEFAULT 0
                );
                CREATE INDEX IF NOT EXISTS account_credentials_account ON account_credentials(account_id);
                CREATE TABLE IF NOT EXISTS account_usage_monthly (
                    month TEXT NOT NULL,
                    account_id TEXT NOT NULL,
                    calls INTEGER NOT NULL DEFAULT 0,
                    runtime_seconds REAL NOT NULL DEFAULT 0,
                    estimated_cost_usd REAL NOT NULL DEFAULT 0,
                    PRIMARY KEY (month, account_id)
                );
                INSERT OR IGNORE INTO lifetime VALUES (1, 0);
            """)
            with self.db:
                self.db.execute("BEGIN IMMEDIATE")
                columns = {row[1] for row in self.db.execute("PRAGMA table_info(history)")}
                for column, col_type in (
                    ("code_started", "REAL"),
                    ("code_duration", "REAL"),
                    ("provider_id", "TEXT NOT NULL DEFAULT ''"),
                    ("account_id", "TEXT NOT NULL DEFAULT ''"),
                ):
                    if column not in columns:
                        self.db.execute(f"ALTER TABLE history ADD COLUMN {column} {col_type}")
                group_columns = {row[1] for row in self.db.execute("PRAGMA table_info(groups)")}
                if "provider_policy" not in group_columns:
                    self.db.execute("ALTER TABLE groups ADD COLUMN provider_policy TEXT NOT NULL DEFAULT ''")
                self.db.execute("CREATE INDEX IF NOT EXISTS history_code_end ON history(code_started + code_duration)")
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
            for group, scope, admission, epoch in self.db.execute(
                "SELECT id, scope, admission, epoch FROM groups"
            )
        }, int(self.setting("default_epoch", "0"))

    def next_epoch(self):
        epoch = int(self.setting("scope_epoch", "0")) + 1
        self.set_setting("scope_epoch", epoch)
        return epoch

    def set_group(self, group, scope, admission, epoch, changed_scope):
        with self.db:
            if changed_scope:
                epoch = self.next_epoch()
            self.db.execute(
                """
                INSERT INTO groups (id, scope, admission, epoch) VALUES (?, ?, ?, ?)
                ON CONFLICT(id) DO UPDATE SET
                    scope = excluded.scope,
                    admission = excluded.admission,
                    epoch = excluded.epoch
                """,
                (group, scope, admission, epoch),
            )
        return epoch

    def load_group_policies(self):
        return {
            group: policy
            for group, policy in self.db.execute(
                "SELECT id, provider_policy FROM groups WHERE provider_policy != ''"
            )
        }

    def set_group_policy(self, group, provider_policy):
        policy = str(provider_policy or "").strip()
        with self.db:
            updated = self.db.execute(
                "UPDATE groups SET provider_policy = ? WHERE id = ?",
                (policy, group),
            )
            if not updated.rowcount:
                self.db.execute(
                    "INSERT INTO groups (id, scope, admission, epoch, provider_policy) VALUES (?, 'inherit', 'inherit', 0, ?)",
                    (group, policy),
                )
        return policy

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
            self.db.execute("DELETE FROM runtime_spans WHERE ended <= ?", (now - 8 * DAY,))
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
                if end > now - 8 * DAY:
                    # 连续运行的多次检查合并为一个区间，避免面板逐条扫描每次检查。
                    updated = self.db.execute("UPDATE runtime_spans SET ended = ? WHERE session = ? AND ended = ?",
                                              (end, ref, start))
                    if not updated.rowcount:
                        self.db.execute("INSERT INTO runtime_spans VALUES (?, ?, ?)", (ref, start, end))
            if stop or now >= deadline:
                self.db.execute("DELETE FROM running WHERE session = ?", (ref,))
            elif end > start:
                self.db.execute("UPDATE running SET started = ? WHERE session = ?", (end, ref))

    def instance_billed_seconds(self, session_creation, now=None):
        """Return rolling seven-day local billing time for each tracked instance.

        Runtime intervals are keyed by session, not provider instance. Clip
        intervals to creation so a previous sandbox in the same session doesn't
        contribute. Missing records aren't proof of zero usage.
        """
        now = time.time() if now is None else now
        window_start = now - 7 * DAY
        refs = {self.ref("session", session): (session, max(window_start, created))
                for session, created in session_creation.items()
                if isinstance(created, (int, float)) and 0 < created <= now}
        totals = {}
        ref_keys = tuple(refs)
        # Bound SQLite bind count and use the existing session/runtime indexes.
        for start in range(0, len(ref_keys), 400):
            batch = ref_keys[start:start + 400]
            params = ",".join("?" for _ in batch)
            stored = self.db.execute(
                f"SELECT session, started, ended FROM runtime_spans "
                f"WHERE session IN ({params}) AND ended > ?",
                (*batch, window_start),
            )
            live = self.db.execute(
                f"SELECT session, started, deadline FROM running WHERE session IN ({params})",
                batch,
            )
            for rows in (stored, live):
                for ref, start_at, end_at in rows:
                    session, lower = refs[ref]
                    seconds = min(now, end_at) - max(lower, start_at)
                    if seconds > 0:
                        totals[session] = totals.get(session, 0.0) + seconds
        return {session: round(seconds, 2) for session, seconds in totals.items()}

    def begin_runtime(self, session, user, group, deadline, now=None, *, keep_longer_deadline=False):
        now = time.time() if now is None else now
        ref = self.ref("session", session)
        with self.db:
            previous = self.db.execute("SELECT started, deadline FROM running WHERE session = ?", (ref,)).fetchone()
            if previous is not None:
                now = max(now, previous[0])
                if keep_longer_deadline:
                    deadline = max(deadline, previous[1])
            self._checkpoint(now, session=ref, stop=True)
            self.db.execute("INSERT INTO running VALUES (?, ?, ?, ?, ?)", (ref, now, deadline, user, group))

    def stop_runtime(self, session, now=None):
        with self.db:
            self._checkpoint(time.time() if now is None else now, session=self.ref("session", session), stop=True)

    def observe_running(self, session, deadline, now, user="", group=""):
        ref = self.ref("session", session)
        with self.db:
            self.db.execute("""
                UPDATE running SET user = COALESCE(NULLIF(user, ''), ?),
                    chat_group = COALESCE(NULLIF(chat_group, ''), ?)
                WHERE session = ? AND (user = '' OR chat_group = '')
            """, (user, group, ref))
            self._checkpoint(now, session=ref)
            self.db.execute("""
                INSERT INTO running VALUES (?, ?, ?, ?, ?)
                ON CONFLICT (session) DO UPDATE SET deadline = excluded.deadline
            """, (ref, now, deadline, user, group))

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
                rate = self.rate
                if not rate and config_get(self.config, "billing_preset") == "off":
                    continue
                if not rate:
                    if runtime_only:
                        continue
                    return "请先设置费用规格预设或每小时费用，再启用月度预算。"
                exceeded = self._monthly_seconds(now, day) * rate / HOUR >= limit
            else:
                row = self.db.execute("SELECT calls, seconds FROM daily WHERE day = ? AND kind = ? AND id = ?",
                                      (day, kind, identity)).fetchone()
                exceeded = row is not None and row[1 if metric == "seconds" else 0] >= limit
            if exceeded:
                return message
        return ""

    def _monthly_seconds(self, now, day):
        seconds, = self.db.execute("SELECT COALESCE(SUM(seconds), 0) FROM daily "
                                   "WHERE kind = 'global' AND day BETWEEN ? AND ?",
                                   (self._month_start(now), day)).fetchone()
        return seconds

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

    def _runtime_limits(self, subjects=None):
        for setting, kind, metric, message in LIMITS:
            if subjects is not None and kind not in subjects:
                continue
            if metric != "seconds" and (metric != "budget" or not self.rate):
                continue
            limit = nonnegative(config_get(self.config, setting))
            if limit:
                yield kind, metric, limit, message

    def has_runtime_limits(self, user, group):
        return next(self._runtime_limits(dict(self._subjects(user, group))), None) is not None

    def runtime_limits_reached(self, sessions, now):
        if next(self._runtime_limits(), None) is None:
            return set()
        with self.db:
            self._checkpoint(now)
            return {session for session, user, group in sessions
                    if self._check_limits(now, int(now // DAY), dict(self._subjects(user, group)), runtime_only=True)}

    def runtime_allowance(self, session, user, group, timeout, pending, now=None):
        """扣除已经使用和仍为其他实例保留的秒数，分配本次云端超时。"""
        now = time.time() if now is None else now
        day = int(now // DAY)
        subjects = dict(self._subjects(user, group))
        limits = list(self._runtime_limits(subjects))
        if not limits:
            return timeout, ""
        ref = self.ref("session", session)
        with self.db:
            self._checkpoint(now)
            running = self.db.execute("SELECT deadline, user, chat_group FROM running WHERE session != ?",
                                      (ref,)).fetchall()
            reservations = [(box_user, box_group, max(0, deadline - now)) for deadline, box_user, box_group in running]
            reservations.extend(pending)
            for kind, metric, limit, message in limits:
                if metric == "budget":
                    used = self._monthly_seconds(now, day)
                    limit = limit / self.rate * HOUR
                    date = datetime.fromtimestamp(now, timezone.utc)
                    month = date.replace(day=28) + timedelta(days=4)
                    period_end = month.replace(day=1, hour=0, minute=0, second=0, microsecond=0).timestamp()
                else:
                    row = self.db.execute("SELECT seconds FROM daily WHERE day = ? AND kind = ? AND id = ?",
                                          (day, kind, subjects[kind])).fetchone()
                    used = row[0] if row else 0
                    period_end = (day + 1) * DAY
                horizon = period_end - now
                reserved = [seconds for box_user, box_group, seconds in reservations
                            if dict(self._subjects(box_user, box_group)).get(kind) == subjects[kind]]
                used += sum(min(horizon, seconds) for seconds in reserved)
                remaining = limit - used
                if remaining < min(horizon, timeout):
                    timeout = int(max(0, remaining))
                elif timeout > horizon:
                    # 超过重置边界的时间也必须有额度；下一周期仍在运行的实例已占用其中一部分。
                    next_reserved = sum(max(0, seconds - horizon) for seconds in reserved)
                    timeout = int(min(timeout, horizon + max(0, limit - next_reserved)))
                if not timeout:
                    return 0, message
        return timeout, ""

    def record(
        self,
        started,
        session,
        key_id,
        result,
        duration,
        reused,
        code_started=None,
        code_duration=None,
        *,
        provider_id="",
        account_id="",
    ):
        with self.db:
            self.db.execute(
                "INSERT INTO history "
                "(started, session, key, result, duration, reused, code_started, code_duration, provider_id, account_id) "
                "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
                (
                    started,
                    self.ref("history", session)[:24],
                    self.ref("key", key_id),
                    result,
                    max(0, duration),
                    reused,
                    code_started,
                    code_duration,
                    str(provider_id or ""),
                    str(account_id or ""),
                ),
            )

    @staticmethod
    def _bucket_seconds(spans, start, now, bucket_size):
        totals = defaultdict(float)
        for span_start, span_end in spans:
            span_start, span_end = max(span_start, start), min(span_end, now)
            if span_end <= span_start:
                continue
            for bucket in range(int(span_start // bucket_size), math.ceil(span_end / bucket_size)):
                totals[bucket] += min(span_end, (bucket + 1) * bucket_size) - max(span_start, bucket * bucket_size)
        return totals

    def _build_window_stats(self, now, window_seconds, bucket_size, runtime_spans, legacy_hours, code_spans):
        start = now - window_seconds
        count, success, failure, timeout, average, reused, activated = self.db.execute("""
            SELECT COUNT(*), COUNT(CASE WHEN result = 'success' THEN 1 END),
                COUNT(CASE WHEN result = 'failure' THEN 1 END),
                COUNT(CASE WHEN result = 'timeout' THEN 1 END), AVG(duration), SUM(reused), COUNT(reused)
            FROM history WHERE started >= ? AND started <= ?
        """, (start, now)).fetchone()

        durations = [
            float(row[0]) for row in self.db.execute(
                "SELECT duration FROM history WHERE started >= ? AND started <= ? ORDER BY duration ASC",
                (start, now),
            ).fetchall()
        ]
        key_rows = self.db.execute("""
            SELECT key, COUNT(*),
                COUNT(CASE WHEN result = 'success' THEN 1 END),
                COUNT(CASE WHEN result = 'failure' THEN 1 END),
                COUNT(CASE WHEN result = 'timeout' THEN 1 END)
            FROM history WHERE started >= ? AND started <= ? AND key != ''
            GROUP BY key ORDER BY COUNT(*) DESC, key ASC
        """, (start, now)).fetchall()

        cur_bucket = int(now // bucket_size)
        first_bucket = int(start // bucket_size)
        bucket_hist = {
            b: {"success": 0, "timeout": 0, "failure": 0}
            for b in range(first_bucket, cur_bucket + 1)
        }
        for ts, res in self.db.execute("SELECT started, result FROM history WHERE started BETWEEN ? AND ?", (start, now)):
            slot = bucket_hist[int(ts // bucket_size)]
            if res in slot:
                slot[res] += 1

        billed_map = self._bucket_seconds(runtime_spans, start, now, bucket_size)
        # 旧数据库只有逐小时汇总；首尾的部分小时按覆盖比例估算。
        for hour, seconds in legacy_hours:
            hour_start = hour * HOUR
            overlap = min(now, hour_start + HOUR) - max(start, hour_start)
            if overlap > 0:
                billed_map[hour_start // bucket_size] += seconds * overlap / HOUR
        code_map = self._bucket_seconds(code_spans, start, now, bucket_size)
        trend = []
        total_exec = 0.0
        total_billed = 0.0
        for b in range(first_bucket, cur_bucket + 1):
            billed_sec = billed_map[b]
            exec_sec = min(code_map[b], billed_sec)
            idle_sec = billed_sec - exec_sec
            total_exec += exec_sec
            total_billed += billed_sec
            trend.append({
                "ts": b * bucket_size,
                **bucket_hist[b],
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

        window_start = now - 7 * DAY
        runtime_spans = self.db.execute("SELECT started, ended FROM runtime_spans WHERE ended > ?",
                                        (window_start,)).fetchall() + active_spans
        legacy_hours = self.db.execute("SELECT hour, seconds FROM hourly WHERE hour >= ?",
                                       (int(window_start // HOUR),)).fetchall()
        code_spans = self.db.execute("SELECT code_started, code_started + code_duration FROM history "
                                     "WHERE code_started + code_duration > ?", (window_start,)).fetchall()

        result = {
            "day": self._build_window_stats(now, DAY, HOUR, runtime_spans, legacy_hours, code_spans),
            "week": self._build_window_stats(now, 7 * DAY, DAY, runtime_spans, legacy_hours, code_spans),
        }

        recent_rows = self.db.execute(
            "SELECT started, duration, result, key, provider_id, account_id "
            "FROM history ORDER BY started DESC, id DESC LIMIT 20"
        ).fetchall()
        result["recent"] = [
            {"started": ts, "seconds": round(float(dur), 2), "result": res, "key_ref": k,
             "provider_id": pid, "account_id": aid}
            for ts, dur, res, k, pid, aid in reversed(recent_rows)
        ]

        lifetime, = self.db.execute("SELECT seconds FROM lifetime WHERE id = 1").fetchone()
        month_stored = self._monthly_seconds(now, cur_day)
        today_stored, = self.db.execute("SELECT COALESCE(SUM(seconds), 0) FROM daily WHERE kind = 'global' AND day = ?",
                                       (cur_day,)).fetchone()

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

    def history_extended(self, session="", key="", result="", page=0, provider_id=""):
        """返回包含 provider_id 与 account_id 的分页执行历史，兼容多云筛选。"""
        conditions = ["started >= ?"]
        params = [time.time() - DAY * self.history_retention_days]
        for column, value in (
            ("session", session),
            ("key", key),
            ("result", result),
            ("provider_id", provider_id),
        ):
            if value:
                conditions.append(f"{column} = ?")
                params.append(value)
        where = " AND ".join(conditions)
        rows = self.db.execute(
            "SELECT started, session, key, result, duration, reused, provider_id, account_id FROM history "
            f"WHERE {where} ORDER BY started DESC, id DESC LIMIT 21 OFFSET ?",
            (*params, page * 20),
        ).fetchall()
        keys = self.db.execute(
            "SELECT DISTINCT key FROM history WHERE started >= ? AND key != '' ORDER BY key",
            (params[0],),
        ).fetchall()
        return rows[:20], len(rows) > 20, [k for k, in keys]

    # ------------------------------------------------------------------
    # 多云供应商状态、凭据加密封装、账号档案与月度用量账本
    # ------------------------------------------------------------------

    def _seal_secret(self, plaintext: str) -> str:
        """使用安装唯一 salt 对凭据做认证流加密后再落库，避免 SQLite 出现明文密钥。"""
        raw = str(plaintext or "").encode("utf-8")
        if not raw:
            return ""
        nonce = secrets.token_bytes(16)
        enc_key = hmac.new(self.salt, b"cred-enc-v1", hashlib.sha256).digest()
        mac_key = hmac.new(self.salt, b"cred-mac-v1", hashlib.sha256).digest()
        stream = bytearray()
        counter = 0
        while len(stream) < len(raw):
            block = hashlib.sha256(enc_key + nonce + counter.to_bytes(4, "big")).digest()
            stream.extend(block)
            counter += 1
        ciphertext = bytes(b ^ s for b, s in zip(raw, stream))
        tag = hmac.new(mac_key, nonce + ciphertext, hashlib.sha256).digest()
        return "v1:" + base64.urlsafe_b64encode(nonce + tag + ciphertext).decode("ascii")

    def _open_secret(self, token: str) -> str:
        text = str(token or "")
        if not text:
            return ""
        if not text.startswith("v1:"):
            return ""
        try:
            blob = base64.urlsafe_b64decode(text[3:].encode("ascii"))
        except Exception:
            return ""
        if len(blob) < 48:
            return ""
        nonce, tag, ciphertext = blob[:16], blob[16:48], blob[48:]
        enc_key = hmac.new(self.salt, b"cred-enc-v1", hashlib.sha256).digest()
        mac_key = hmac.new(self.salt, b"cred-mac-v1", hashlib.sha256).digest()
        expected = hmac.new(mac_key, nonce + ciphertext, hashlib.sha256).digest()
        if not hmac.compare_digest(tag, expected):
            return ""
        stream = bytearray()
        counter = 0
        while len(stream) < len(ciphertext):
            block = hashlib.sha256(enc_key + nonce + counter.to_bytes(4, "big")).digest()
            stream.extend(block)
            counter += 1
        raw = bytes(b ^ s for b, s in zip(ciphertext, stream))
        try:
            return raw.decode("utf-8")
        except UnicodeDecodeError:
            return ""

    @staticmethod
    def month_key(now=None) -> str:
        ts = time.time() if now is None else now
        return datetime.fromtimestamp(ts, timezone.utc).strftime("%Y-%m")

    def get_provider_states(self) -> dict[str, str]:
        rows = self.db.execute("SELECT provider_id, state FROM provider_states").fetchall()
        return {pid: state for pid, state in rows}

    def set_provider_state(self, provider_id: str, state: str, now=None):
        now = time.time() if now is None else now
        with self.db:
            self.db.execute(
                "INSERT OR REPLACE INTO provider_states (provider_id, state, updated_at) VALUES (?, ?, ?)",
                (str(provider_id), str(state), float(now)),
            )

    def list_provider_accounts(self) -> list[dict]:
        rows = self.db.execute(
            """
            SELECT account_id, provider_id, alias, state, priority, lane, options_json,
                   billing_mode, manual_remaining_usd, manual_calibrated_at,
                   last_checked_at, last_check_ok, last_check_error, last_quota_json,
                   created_at, updated_at
            FROM provider_accounts
            ORDER BY priority ASC, created_at ASC, account_id ASC
            """
        ).fetchall()
        accounts = []
        for row in rows:
            try:
                options = json.loads(row[6] or "{}")
            except Exception:
                options = {}
            if not isinstance(options, dict):
                options = {}
            try:
                quota_payload = json.loads(row[13] or "{}")
            except Exception:
                quota_payload = {}
            if not isinstance(quota_payload, dict):
                quota_payload = {}
            accounts.append(
                {
                    "account_id": row[0],
                    "provider_id": row[1],
                    "alias": row[2],
                    "state": row[3],
                    "priority": int(row[4]),
                    "lane": row[5] or "free",
                    "options": options,
                    "billing_mode": row[7] or "free_tier",
                    "manual_remaining_usd": row[8],
                    "manual_calibrated_at": row[9],
                    "last_checked_at": row[10],
                    "last_check_ok": None if row[11] is None else bool(row[11]),
                    "last_check_error": row[12] or "",
                    "last_quota": quota_payload,
                    "created_at": float(row[14] or 0),
                    "updated_at": float(row[15] or 0),
                }
            )
        return accounts

    def upsert_provider_account(
        self,
        *,
        account_id: str,
        provider_id: str,
        alias: str = "",
        state: str = "enabled",
        priority: int = 100,
        lane: str = "free",
        options: dict = None,
        billing_mode: str = "free_tier",
        now=None,
    ):
        now = time.time() if now is None else now
        opts_json = json.dumps(options or {}, ensure_ascii=False, sort_keys=True)
        with self.db:
            self.db.execute(
                """
                INSERT INTO provider_accounts (
                    account_id, provider_id, alias, state, priority, lane,
                    options_json, billing_mode, created_at, updated_at
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                ON CONFLICT(account_id) DO UPDATE SET
                    provider_id = excluded.provider_id,
                    alias = excluded.alias,
                    state = excluded.state,
                    priority = excluded.priority,
                    lane = excluded.lane,
                    options_json = excluded.options_json,
                    billing_mode = excluded.billing_mode,
                    updated_at = excluded.updated_at
                """,
                (
                    str(account_id),
                    str(provider_id),
                    str(alias or ""),
                    str(state or "enabled"),
                    int(priority),
                    str(lane or "free"),
                    opts_json,
                    str(billing_mode or "free_tier"),
                    float(now),
                    float(now),
                ),
            )

    def delete_provider_account(self, account_id: str):
        with self.db:
            self.db.execute("DELETE FROM account_credentials WHERE account_id = ?", (str(account_id),))
            self.db.execute("DELETE FROM provider_accounts WHERE account_id = ?", (str(account_id),))

    def set_provider_account_state(self, account_id: str, state: str, now=None):
        now = time.time() if now is None else now
        with self.db:
            self.db.execute(
                "UPDATE provider_accounts SET state = ?, updated_at = ? WHERE account_id = ?",
                (str(state), float(now), str(account_id)),
            )

    def calibrate_account_quota(self, account_id: str, remaining_usd, now=None):
        now = time.time() if now is None else now
        value = None if remaining_usd is None else float(remaining_usd)
        calibrated_at = float(now) if value is not None else None
        with self.db:
            self.db.execute(
                """
                UPDATE provider_accounts
                SET manual_remaining_usd = ?, manual_calibrated_at = ?, updated_at = ?
                WHERE account_id = ?
                """,
                (value, calibrated_at, float(now), str(account_id)),
            )

    def update_account_health(
        self,
        account_id: str,
        *,
        ok: bool,
        error: str = "",
        quota_payload: dict = None,
        now=None,
    ):
        now = time.time() if now is None else now
        quota_json = json.dumps(quota_payload or {}, ensure_ascii=False, sort_keys=True)
        with self.db:
            self.db.execute(
                """
                UPDATE provider_accounts
                SET last_checked_at = ?, last_check_ok = ?, last_check_error = ?,
                    last_quota_json = ?, updated_at = ?
                WHERE account_id = ?
                """,
                (float(now), 1 if ok else 0, str(error or "")[:240], quota_json, float(now), str(account_id)),
            )

    def list_account_credentials(self, account_id: str = "") -> list[dict]:
        query = (
            "SELECT cred_id, account_id, secret_enc, fingerprint, alias, retired, cooldown_until, created_at "
            "FROM account_credentials"
        )
        params = ()
        if account_id:
            query += " WHERE account_id = ?"
            params = (str(account_id),)
        query += " ORDER BY created_at ASC, cred_id ASC"
        rows = self.db.execute(query, params).fetchall()
        items = []
        for row in rows:
            items.append(
                {
                    "cred_id": row[0],
                    "account_id": row[1],
                    "secret": self._open_secret(row[2]),
                    "fingerprint": row[3],
                    "alias": row[4] or "",
                    "retired": bool(row[5]),
                    "cooldown_until": float(row[6] or 0),
                    "created_at": float(row[7] or 0),
                }
            )
        return items

    def add_account_credential(
        self,
        *,
        cred_id: str,
        account_id: str,
        secret: str,
        fingerprint: str,
        alias: str = "",
        now=None,
    ):
        now = time.time() if now is None else now
        sealed = self._seal_secret(secret)
        with self.db:
            self.db.execute(
                """
                INSERT INTO account_credentials (
                    cred_id, account_id, secret_enc, fingerprint, alias, retired, cooldown_until, created_at
                ) VALUES (?, ?, ?, ?, ?, 0, 0, ?)
                ON CONFLICT(cred_id) DO UPDATE SET
                    account_id = excluded.account_id,
                    secret_enc = excluded.secret_enc,
                    fingerprint = excluded.fingerprint,
                    alias = excluded.alias
                """,
                (str(cred_id), str(account_id), sealed, str(fingerprint), str(alias or ""), float(now)),
            )

    def remove_account_credential(self, account_id: str, cred_id: str):
        with self.db:
            result = self.db.execute(
                "DELETE FROM account_credentials WHERE account_id = ? AND cred_id = ?",
                (str(account_id), str(cred_id)),
            )
            if not result.rowcount:
                raise KeyError("未找到对应账号的凭据。")

    def set_credential_retired(self, cred_id: str, retired: bool):
        with self.db:
            self.db.execute(
                "UPDATE account_credentials SET retired = ? WHERE cred_id = ?",
                (1 if retired else 0, str(cred_id)),
            )

    def rename_account_credential(self, cred_id: str, alias: str):
        with self.db:
            self.db.execute(
                "UPDATE account_credentials SET alias = ? WHERE cred_id = ?",
                (str(alias or ""), str(cred_id)),
            )

    def record_account_usage(
        self,
        account_id: str,
        *,
        calls: int = 0,
        runtime_seconds: float = 0.0,
        estimated_cost_usd: float = 0.0,
        now=None,
    ):
        if not account_id:
            return
        month = self.month_key(now)
        with self.db:
            self.db.execute(
                """
                INSERT INTO account_usage_monthly (month, account_id, calls, runtime_seconds, estimated_cost_usd)
                VALUES (?, ?, ?, ?, ?)
                ON CONFLICT(month, account_id) DO UPDATE SET
                    calls = account_usage_monthly.calls + excluded.calls,
                    runtime_seconds = account_usage_monthly.runtime_seconds + excluded.runtime_seconds,
                    estimated_cost_usd = account_usage_monthly.estimated_cost_usd + excluded.estimated_cost_usd
                """,
                (
                    month,
                    str(account_id),
                    max(0, int(calls)),
                    max(0.0, float(runtime_seconds)),
                    max(0.0, float(estimated_cost_usd)),
                ),
            )

    def get_account_monthly_usage(self, account_id: str = "", now=None) -> dict[str, dict]:
        month = self.month_key(now)
        if account_id:
            rows = self.db.execute(
                "SELECT account_id, calls, runtime_seconds, estimated_cost_usd "
                "FROM account_usage_monthly WHERE month = ? AND account_id = ?",
                (month, str(account_id)),
            ).fetchall()
        else:
            rows = self.db.execute(
                "SELECT account_id, calls, runtime_seconds, estimated_cost_usd "
                "FROM account_usage_monthly WHERE month = ?",
                (month,),
            ).fetchall()
        return {
            row[0]: {
                "month": month,
                "calls": int(row[1] or 0),
                "runtime_seconds": float(row[2] or 0.0),
                "estimated_cost_usd": float(row[3] or 0.0),
            }
            for row in rows
        }

    def get_account_lifetime_cost(self, account_id: str = "") -> dict[str, float]:
        """汇总每个账号在全部自然月累计产生的估算美元花费（防跨月校准回弹）。"""
        if account_id:
            rows = self.db.execute(
                "SELECT account_id, COALESCE(SUM(estimated_cost_usd), 0) "
                "FROM account_usage_monthly WHERE account_id = ? GROUP BY account_id",
                (str(account_id),),
            ).fetchall()
        else:
            rows = self.db.execute(
                "SELECT account_id, COALESCE(SUM(estimated_cost_usd), 0) "
                "FROM account_usage_monthly GROUP BY account_id"
            ).fetchall()
        return {row[0]: float(row[1] or 0.0) for row in rows}
