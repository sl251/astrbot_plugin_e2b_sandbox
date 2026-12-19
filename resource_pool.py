"""多云供应商账号池、凭据加密绑定、四态额度账本与全局脱敏控制。"""

import asyncio
import copy
import hashlib
import json
import math
import re
import time
import uuid

from .api_keys import ApiKeyPool, KeyInCooldownError, _parse_key_entry
from .constants import INACTIVE_SESSION_STATES
from .utils import config_get, resolve_billing_rate

LEGACY_E2B_ACCOUNT_ID = "e2b_legacy"
VALID_PROVIDER_STATES = frozenset(("enabled", "draining", "disabled"))
VALID_ACCOUNT_STATES = frozenset(("enabled", "draining", "disabled", "exhausted"))
VALID_LANES = frozenset(("free", "paid"))

# 内置免费层基准，作为尚未校准时的本地估算基线
FREE_TIER_PRESETS = {
    "e2b": {
        "free_tier_usd": 100.0,
        "default_hourly_usd": 0.1170,
        "saved_vm_limit": 0,
        "label": "注册 $100 一次性额度（本地倒推/手动校准）",
    },
    "freestyle": {
        "free_tier_usd": 0.0,
        "default_hourly_usd": 0.0,
        "saved_vm_limit": 10,
        "label": "约 10 台 Saved VM · 官方 fleet_counts 实测",
    },
    "e2b_compatible": {
        "free_tier_usd": 10.0,
        "default_hourly_usd": 0.1170,
        "saved_vm_limit": 0,
        "label": "Novita $10 体验金（按运行时长本地估算）",
    },
    "blaxel": {
        "free_tier_usd": 0.0,
        "default_hourly_usd": 0.0,
        "saved_vm_limit": 0,
        "label": "无限期休眠免账单 / 开发者免费层",
    },
}


def _safe_float(value, default=None):
    if value is None or isinstance(value, bool):
        return default
    try:
        num = float(value)
    except (TypeError, ValueError, OverflowError):
        return default
    return num if math.isfinite(num) else default


def _safe_int(value, default=0, minimum=None, maximum=None):
    if isinstance(value, bool):
        return default
    try:
        num = int(value)
    except (TypeError, ValueError, OverflowError):
        return default
    if minimum is not None:
        num = max(minimum, num)
    if maximum is not None:
        num = min(maximum, num)
    return num


def _clean_alias(text: str) -> str:
    return re.sub(r"[\x00-\x1f\x7f]", " ", str(text or "")).strip()[:40]


def _normalize_options(raw) -> dict:
    if isinstance(raw, dict):
        result = {}
        for k, v in raw.items():
            key = str(k or "").strip()
            if not key or v is None:
                continue
            if isinstance(v, (str, int, float, bool)):
                result[key] = v
        return result
    return {}


class ResourceInUseError(ValueError):
    """删除会使已有会话或正在创建的实例失去管理凭据。"""


class ResourcePool:
    """统一管理遗留 E2B 密钥池、配置声明账号与 SQLite 动态账号的多云凭据资源池。"""

    def __init__(self, config, usage, key_pool: ApiKeyPool, registry):
        self.config = config
        self.usage = usage
        self.key_pool = key_pool
        self.registry = registry
        self._cooldown_until: dict[str, float] = {}
        self._cred_health: dict[str, dict] = {}
        self._creation_locks: dict[str, asyncio.Lock] = {}
        self._rr_cursors: dict[str, int] = {}
        self._rr_lock = asyncio.Lock()
        # 让遗留 ApiKeyPool.redact() 同步脱敏所有多云账号与加密库凭据
        self.key_pool._extra_secrets_getter = self.all_secrets

    # ------------------------------------------------------------------
    # 凭据标识与全局脱敏
    # ------------------------------------------------------------------

    @staticmethod
    def fingerprint(secret: str) -> str:
        return "sha256:" + hashlib.sha256(str(secret or "").encode("utf-8")).hexdigest()

    def _parse_config_accounts(self) -> list[dict]:
        raw = config_get(self.config, "provider_accounts", [])
        if isinstance(raw, str):
            text = raw.strip()
            if not text:
                return []
            try:
                raw = json.loads(text)
            except Exception:
                return []
        if not isinstance(raw, (list, tuple)):
            return []
        parsed = []
        for idx, item in enumerate(raw):
            if isinstance(item, str):
                try:
                    item = json.loads(item)
                except Exception:
                    continue
            if not isinstance(item, dict):
                continue
            provider_id = str(item.get("provider_id") or "").strip()
            if not provider_id:
                continue
            account_id = str(item.get("account_id") or "").strip() or f"cfg_{provider_id}_{idx + 1}"
            lane = str(item.get("lane") or "free").strip().lower()
            if lane not in VALID_LANES:
                lane = "free"
            state = str(item.get("state") or "enabled").strip().lower()
            if state not in VALID_ACCOUNT_STATES:
                state = "enabled"
            secrets_raw = item.get("api_keys")
            if secrets_raw is None and item.get("api_key"):
                secrets_raw = [item.get("api_key")]
            elif isinstance(secrets_raw, str):
                secrets_raw = re.split(r"[,\r\n]+", secrets_raw)
            elif not isinstance(secrets_raw, (list, tuple)):
                secrets_raw = []
            creds = []
            seen_fp = set()
            for entry in secrets_raw:
                sec, alias = _parse_key_entry(str(entry))
                if not sec:
                    continue
                fp = self.fingerprint(sec)
                if fp in seen_fp:
                    continue
                seen_fp.add(fp)
                creds.append(
                    {
                        "cred_id": fp,
                        "account_id": account_id,
                        "secret": sec,
                        "fingerprint": fp,
                        "alias": _clean_alias(alias),
                        "retired": fp in self.key_pool.retired,
                        "source": "config",
                    }
                )
            parsed.append(
                {
                    "account_id": account_id,
                    "provider_id": provider_id,
                    "alias": _clean_alias(item.get("alias") or f"{provider_id} 配置账号 #{idx + 1}"),
                    "state": state,
                    "priority": _safe_int(item.get("priority"), 100, minimum=1, maximum=9999),
                    "lane": lane,
                    "options": _normalize_options(item.get("options")),
                    "billing_mode": str(item.get("billing_mode") or "free_tier").strip() or "free_tier",
                    "credentials": creds,
                    "source": "config",
                }
            )
        return parsed

    def _build_accounts_map(self) -> dict[str, dict]:
        db_accounts = {row["account_id"]: row for row in self.usage.list_provider_accounts()}
        db_creds = self.usage.list_account_credentials()
        creds_by_account: dict[str, list[dict]] = {}
        for row in db_creds:
            creds_by_account.setdefault(row["account_id"], []).append(
                {
                    "cred_id": row["cred_id"],
                    "account_id": row["account_id"],
                    "secret": row["secret"],
                    "fingerprint": row["fingerprint"],
                    "alias": _clean_alias(row["alias"]),
                    "retired": bool(row["retired"]),
                    "cooldown_until": float(row.get("cooldown_until") or 0),
                    "source": "sqlite",
                }
            )

        accounts: dict[str, dict] = {}

        # 1. 遗留 E2B 密钥池优先兼容映射，实时反映单测/旧配置的 _key_pool 变更
        if self.key_pool.has_keys or LEGACY_E2B_ACCOUNT_ID in db_accounts:
            overlay = db_accounts.get(LEGACY_E2B_ACCOUNT_ID, {})
            legacy_creds = []
            seen_fp = set()
            for key_id in self.key_pool._order:
                secret = self.key_pool._keys.get(key_id, "")
                if not secret:
                    continue
                seen_fp.add(key_id)
                legacy_creds.append(
                    {
                        "cred_id": key_id,
                        "account_id": LEGACY_E2B_ACCOUNT_ID,
                        "secret": secret,
                        "fingerprint": key_id,
                        "alias": self.key_pool.alias(key_id),
                        "retired": key_id in self.key_pool.retired,
                        "source": "legacy_e2b",
                    }
                )
            for row in creds_by_account.get(LEGACY_E2B_ACCOUNT_ID, ()):
                if row["fingerprint"] not in seen_fp:
                    legacy_creds.append(row)
            accounts[LEGACY_E2B_ACCOUNT_ID] = {
                "account_id": LEGACY_E2B_ACCOUNT_ID,
                "provider_id": "e2b",
                "alias": overlay.get("alias") or "E2B 默认池",
                "state": overlay.get("state") or "enabled",
                "priority": overlay.get("priority", 10),
                "lane": overlay.get("lane") or "free",
                "options": copy.deepcopy(overlay.get("options") or {}),
                "billing_mode": overlay.get("billing_mode") or "free_tier",
                "manual_remaining_usd": overlay.get("manual_remaining_usd"),
                "manual_calibrated_at": overlay.get("manual_calibrated_at"),
                "last_checked_at": overlay.get("last_checked_at"),
                "last_check_ok": overlay.get("last_check_ok"),
                "last_check_error": overlay.get("last_check_error") or "",
                "last_quota": copy.deepcopy(overlay.get("last_quota") or {}),
                "credentials": legacy_creds,
                "source": "legacy_e2b",
                "readonly_keys": True,
            }

        # 2. Schema 配置中声明的账号
        for cfg_acc in self._parse_config_accounts():
            acc_id = cfg_acc["account_id"]
            if acc_id == LEGACY_E2B_ACCOUNT_ID:
                continue
            accounts[acc_id] = {
                "account_id": acc_id,
                "provider_id": cfg_acc["provider_id"],
                "alias": cfg_acc["alias"],
                "state": cfg_acc["state"],
                "priority": cfg_acc["priority"],
                "lane": cfg_acc["lane"],
                "options": cfg_acc["options"],
                "billing_mode": cfg_acc["billing_mode"],
                "manual_remaining_usd": None,
                "manual_calibrated_at": None,
                "last_checked_at": None,
                "last_check_ok": None,
                "last_check_error": "",
                "last_quota": {},
                "credentials": cfg_acc["credentials"],
                "source": "config",
                "readonly_keys": True,
            }

        # 3. SQLite 动态账号覆盖或新增（config 来源账号仅叠加校准与健康状态，不覆盖静态配置权威性）
        for acc_id, row in db_accounts.items():
            if acc_id == LEGACY_E2B_ACCOUNT_ID:
                continue
            existing = accounts.get(acc_id)
            if existing and existing.get("source") == "config":
                merged_opts = copy.deepcopy(existing["options"])
                for cal_k in ("calibrated_month", "calibrated_spent", "calibrated_total_usd"):
                    if cal_k in row["options"]:
                        merged_opts[cal_k] = row["options"][cal_k]
                existing["options"] = merged_opts
                existing["manual_remaining_usd"] = row["manual_remaining_usd"]
                existing["manual_calibrated_at"] = row["manual_calibrated_at"]
                existing["last_checked_at"] = row["last_checked_at"]
                existing["last_check_ok"] = row["last_check_ok"]
                existing["last_check_error"] = row["last_check_error"] or ""
                existing["last_quota"] = copy.deepcopy(row["last_quota"])
                continue
            creds = list(creds_by_account.get(acc_id, ()))
            accounts[acc_id] = {
                "account_id": acc_id,
                "provider_id": row["provider_id"],
                "alias": row["alias"] or row["provider_id"],
                "state": row["state"] or "enabled",
                "priority": row["priority"],
                "lane": row["lane"] or "free",
                "options": copy.deepcopy(row["options"]),
                "billing_mode": row["billing_mode"] or "free_tier",
                "manual_remaining_usd": row["manual_remaining_usd"],
                "manual_calibrated_at": row["manual_calibrated_at"],
                "last_checked_at": row["last_checked_at"],
                "last_check_ok": row["last_check_ok"],
                "last_check_error": row["last_check_error"] or "",
                "last_quota": copy.deepcopy(row["last_quota"]),
                "credentials": creds,
                "source": "sqlite",
                "readonly_keys": False,
            }

        return accounts

    def all_secrets(self, *, accounts=None) -> list[str]:
        """收集全部账号下的原始凭据（含复合凭据拆分后的 token）用于全局脱敏。"""
        secrets_list = list(self.key_pool._keys.values())
        for acc in (accounts if accounts is not None else self._build_accounts_map()).values():
            for cred in acc.get("credentials", ()):
                sec = cred.get("secret")
                if sec:
                    secrets_list.append(sec)
                    if ":" in sec:
                        _, _, bare = sec.partition(":")
                        if bare and len(bare) >= 4:
                            secrets_list.append(bare)
        return [s for s in secrets_list if s]

    def redact(self, value) -> str:
        text = str(value)
        for secret in sorted(set(self.all_secrets()), key=len, reverse=True):
            if secret:
                text = text.replace(secret, "[REDACTED]")
        return text

    # ------------------------------------------------------------------
    # 供应商启停状态与摘要
    # ------------------------------------------------------------------

    def provider_state(self, provider_id: str) -> str:
        states = self.usage.get_provider_states()
        state = states.get(str(provider_id or ""), "enabled")
        return state if state in VALID_PROVIDER_STATES else "enabled"

    def set_provider_state(self, provider_id: str, state: str):
        if state not in VALID_PROVIDER_STATES:
            raise ValueError("不支持的供应商状态。")
        if self.registry.get(provider_id) is None:
            raise ValueError("供应商未注册。")
        self.usage.set_provider_state(provider_id, state)

    def has_any_configured_credentials(self) -> bool:
        if self.key_pool.has_keys:
            return True
        for acc in self._build_accounts_map().values():
            if acc.get("credentials"):
                return True
        return False

    # ------------------------------------------------------------------
    # 四态额度估算、健康度与账号视图
    # ------------------------------------------------------------------

    @staticmethod
    def _saved_vm_counts(sandbox_sessions: dict | None) -> dict[str, int]:
        counts: dict[str, int] = {}
        if not isinstance(sandbox_sessions, dict):
            return counts
        for meta in sandbox_sessions.values():
            if not isinstance(meta, dict):
                continue
            if meta.get("status") in INACTIVE_SESSION_STATES:
                acc_id = str(meta.get("account_id") or "")
                pid = str(meta.get("provider_id") or "e2b")
                key = acc_id or f"provider:{pid}"
                counts[key] = counts.get(key, 0) + 1
        return counts

    @staticmethod
    def _quota_preset(account):
        pid = account["provider_id"]
        options = account.get("options") or {}
        if pid == "e2b_compatible":
            # 自定义和旧版只填写域名的账号没有 Novita 的额度依据。
            if options.get("preset") == "custom" or any(options.get(k) for k in ("domain", "base_url", "api_url")):
                return {}
        if pid == "freestyle" and account.get("lane") == "paid":
            return {}
        return FREE_TIER_PRESETS.get(pid, {})

    def _hourly_rate(self, account):
        _, configured = resolve_billing_rate(self.config)
        return configured if configured > 0 else float(self._quota_preset(account).get("default_hourly_usd") or 0)

    def compute_quota(
        self,
        account: dict,
        monthly_usage: dict | None = None,
        saved_vm_count: int = 0,
    ) -> dict:
        """按 四态优先级（官方实测 -> 手动校准账本 -> 本地免费估算 -> 未知）计算额度。"""
        provider_id = account["provider_id"]
        preset = self._quota_preset(account)
        monthly_usage = monthly_usage or {}
        month_calls = int(monthly_usage.get("calls") or 0)
        month_runtime = float(monthly_usage.get("runtime_seconds") or 0.0)
        month_cost = float(monthly_usage.get("estimated_cost_usd") or 0.0)
        last_quota = account.get("last_quota") or {}
        options = account.get("options") or {}
        saved_limit = int(preset.get("saved_vm_limit") or 0)

        # 实例数与美元余额独立。列表不完整时不能把未知的总数当作零。
        fleet = last_quota.get("fleet_counts")
        if not isinstance(fleet, dict) and last_quota.get("saved_count") is not None:
            fleet = {
                "total": last_quota["saved_count"],
                "running": last_quota.get("running_count") or 0,
                "paused": last_quota.get("paused_count") or 0,
            }
        if isinstance(fleet, dict) and fleet.get("total") is not None:
            saved_vm_count = _safe_int(fleet["total"], saved_vm_count, minimum=0)
            saved_limit = _safe_int(last_quota.get("saved_vm_limit"), saved_limit, minimum=0)
        else:
            fleet = None

        # 1. 供应商返回的金额
        if last_quota.get("remaining_usd") is not None:
            rem = max(0.0, float(last_quota["remaining_usd"]))
            lim = _safe_float(last_quota.get("limit_usd"))
            return {
                "quota_source": "official_api",
                "quota_confidence": "high",
                "remaining_usd": round(rem, 4),
                "limit_usd": round(lim, 4) if lim is not None else None,
                "used_usd": round(month_cost, 4),
                "month_calls": month_calls,
                "month_runtime_seconds": round(month_runtime, 1),
                "saved_vm_count": saved_vm_count,
                "saved_vm_limit": saved_limit,
                "exhausted": rem <= 0.001,
            }

        # 2. 手动校准账本（基于全历史累计花费差值，避免自然月切换时剩余额度回弹）
        manual = account.get("manual_remaining_usd")
        if manual is not None:
            lifetime_cost = float(self.usage.get_account_lifetime_cost(account["account_id"]).get(account["account_id"], month_cost))
            if "calibrated_total_usd" in options:
                base_total = float(_safe_float(options.get("calibrated_total_usd"), 0.0) or 0.0)
                delta_spent = max(0.0, lifetime_cost - base_total)
            else:
                baseline_month = str(options.get("calibrated_month") or "")
                baseline_spent = float(_safe_float(options.get("calibrated_spent"), 0.0) or 0.0)
                current_month = self.usage.month_key()
                if baseline_month == current_month:
                    delta_spent = max(0.0, month_cost - baseline_spent)
                elif baseline_month:
                    delta_spent = month_cost
                else:
                    delta_spent = 0.0
            remaining = max(0.0, float(manual) - delta_spent)
            return {
                "quota_source": "calibrated_ledger",
                "quota_confidence": "medium",
                "remaining_usd": round(remaining, 4),
                "limit_usd": round(float(manual), 4),
                "used_usd": round(month_cost, 4),
                "month_calls": month_calls,
                "month_runtime_seconds": round(month_runtime, 1),
                "saved_vm_count": saved_vm_count,
                "saved_vm_limit": saved_limit,
                "exhausted": remaining <= 0.001,
            }

        # 3. 本地免费基准估算（一次性额度按累计花费扣除，避免跨月重置）
        free_base = float(preset.get("free_tier_usd") or 0.0)
        if account.get("lane") == "free" and free_base > 0:
            lifetime_cost = float(self.usage.get_account_lifetime_cost(account["account_id"]).get(account["account_id"], month_cost))
            used_for_cap = lifetime_cost if account["provider_id"] in ("e2b", "e2b_compatible") else month_cost
            remaining = max(0.0, free_base - used_for_cap)
            return {
                "quota_source": "local_estimate",
                "quota_confidence": "low",
                "remaining_usd": round(remaining, 4),
                "limit_usd": round(free_base, 4),
                "used_usd": round(month_cost, 4),
                "month_calls": month_calls,
                "month_runtime_seconds": round(month_runtime, 1),
                "saved_vm_count": saved_vm_count,
                "saved_vm_limit": saved_limit,
                "exhausted": remaining <= 0.001,
            }

        # 4. 未知额度（带保存计数展示）
        return {
            "quota_source": "fleet_counts" if fleet and saved_limit else "unknown",
            "quota_confidence": "high" if fleet and saved_limit else "low",
            "fleet_counts": fleet,
            "remaining_usd": None,
            "limit_usd": None,
            "used_usd": round(month_cost, 4),
            "month_calls": month_calls,
            "month_runtime_seconds": round(month_runtime, 1),
            "saved_vm_count": saved_vm_count,
            "saved_vm_limit": saved_limit,
            "exhausted": False,
        }

    def _cred_cooldown_remaining(self, account_id: str, cred: dict, now: float) -> int:
        fp = cred.get("fingerprint") or ""
        until = max(
            float(self._cooldown_until.get(f"{account_id}:{fp}", 0.0)),
            float(self.key_pool._cooldown_until.get(fp, 0.0)) if account_id == LEGACY_E2B_ACCOUNT_ID else 0.0,
        )
        return max(0, math.ceil(until - now))

    def _account_effective_status(self, acc: dict, quota: dict, now: float) -> str:
        prov_state = self.provider_state(acc["provider_id"])
        acc_state = acc.get("state") or "enabled"
        if prov_state == "disabled" or acc_state == "disabled":
            return "disabled"
        if prov_state == "draining" or acc_state == "draining":
            return "draining"
        if acc_state == "exhausted" or quota.get("exhausted"):
            return "exhausted"
        creds = acc.get("credentials") or []
        if not creds:
            return "unconfigured"
        usable = [
            c for c in creds
            if not c.get("retired") and self._cred_cooldown_remaining(acc["account_id"], c, now) <= 0
        ]
        if usable:
            return "enabled"
        if all(c.get("retired") for c in creds):
            return "disabled"
        return "cooldown"

    def list_accounts(self, provider_id: str = "", sandbox_sessions: dict | None = None, *, accounts=None) -> list[dict]:
        """返回供面板/路由/诊断消费的安全脱敏账号列表（绝不返回明文 secret）。"""
        now = time.monotonic()
        monthly_all = self.usage.get_account_monthly_usage()
        saved_counts = self._saved_vm_counts(sandbox_sessions)
        if accounts is None:
            accounts = self._build_accounts_map()

        bound_by_account: dict[str, int] = {}
        running_by_cred: dict[str, int] = {}
        bound_by_cred: dict[str, int] = {}
        if isinstance(sandbox_sessions, dict):
            for meta in sandbox_sessions.values():
                if not isinstance(meta, dict):
                    continue
                acc_id = str(meta.get("account_id") or "")
                if not acc_id and (meta.get("provider_id") in (None, "", "e2b")):
                    acc_id = LEGACY_E2B_ACCOUNT_ID
                if acc_id:
                    bound_by_account[acc_id] = bound_by_account.get(acc_id, 0) + 1
                kid = str(meta.get("key_id") or "")
                if kid:
                    ckey = f"{acc_id}:{kid}" if acc_id else kid
                    bound_by_cred[ckey] = bound_by_cred.get(ckey, 0) + 1
                    if meta.get("status") not in INACTIVE_SESSION_STATES:
                        running_by_cred[ckey] = running_by_cred.get(ckey, 0) + 1

        items = []
        for acc_id, acc in accounts.items():
            if provider_id and acc["provider_id"] != provider_id:
                continue
            saved_n = saved_counts.get(acc_id, saved_counts.get(f"provider:{acc['provider_id']}", 0))
            quota = self.compute_quota(acc, monthly_all.get(acc_id), saved_vm_count=saved_n)
            quota["hourly_usd"] = self._hourly_rate(acc)
            # 云端测活是历史快照，不能因过时的计数永久锁住本地已清理的账号。
            quota["saved_full"] = bool(quota["saved_vm_limit"] and saved_n >= quota["saved_vm_limit"])
            status = self._account_effective_status(acc, quota, now)
            creds_safe = []
            for idx, cred in enumerate(acc.get("credentials") or (), start=1):
                cd = self._cred_cooldown_remaining(acc_id, cred, now)
                fp = cred["fingerprint"]
                health = self._cred_health.get(f"{acc_id}:{fp}") or {}
                ckey = f"{acc_id}:{fp}"
                creds_safe.append(
                    {
                        "cred_id": cred["cred_id"],
                        "key_ref": self.usage.ref("key", fp),
                        "label": cred["alias"] or f"凭据 #{idx}",
                        "alias": cred["alias"],
                        "retired": bool(cred["retired"]),
                        "cooldown_seconds": cd,
                        "available": not cred["retired"] and cd <= 0,
                        "fingerprint_short": fp[-8:],
                        "source": cred.get("source") or acc["source"],
                        "bound_sessions": bound_by_cred.get(ckey, 0),
                        "running_sessions": running_by_cred.get(ckey, 0),
                        "latency_ms": health.get("latency_ms"),
                        "last_check_ok": health.get("ok"),
                        "last_check_error": health.get("error", ""),
                    }
                )
            items.append(
                {
                    "account_id": acc_id,
                    "provider_id": acc["provider_id"],
                    "alias": acc["alias"],
                    "state": acc["state"],
                    "effective_status": status,
                    "priority": acc["priority"],
                    "lane": acc["lane"],
                    "billing_mode": acc["billing_mode"],
                    "options": copy.deepcopy(acc["options"]),
                    "source": acc["source"],
                    "readonly_keys": bool(acc.get("readonly_keys")),
                    "credential_count": len(creds_safe),
                    "active_credential_count": sum(1 for c in creds_safe if c["available"]),
                    "credentials": creds_safe,
                    "bound_sessions": bound_by_account.get(acc_id, 0),
                    "quota": quota,
                    "manual_remaining_usd": acc.get("manual_remaining_usd"),
                    "manual_calibrated_at": acc.get("manual_calibrated_at"),
                    "last_checked_at": acc.get("last_checked_at"),
                    "last_check_ok": acc.get("last_check_ok"),
                    "last_check_error": acc.get("last_check_error") or "",
                }
            )
        items.sort(key=lambda x: (x["priority"], x["provider_id"], x["account_id"]))
        return items

    def list_providers_summary(self, sandbox_sessions: dict | None = None, *, all_accounts=None) -> list[dict]:
        """汇总每个已注册供应商的能力、状态、免费额度说明、实例数与账号数。"""
        descriptors = self.registry.describe_providers()
        if all_accounts is None:
            all_accounts = self.list_accounts(sandbox_sessions=sandbox_sessions)
        by_provider: dict[str, list[dict]] = {}
        for acc in all_accounts:
            by_provider.setdefault(acc["provider_id"], []).append(acc)

        running_counts: dict[str, int] = {}
        idle_counts: dict[str, int] = {}
        paused_counts: dict[str, int] = {}
        if isinstance(sandbox_sessions, dict):
            for meta in sandbox_sessions.values():
                if not isinstance(meta, dict):
                    continue
                pid = str(meta.get("provider_id") or "e2b")
                if meta.get("status") == "idle":
                    idle_counts[pid] = idle_counts.get(pid, 0) + 1
                elif meta.get("status") == "paused":
                    paused_counts[pid] = paused_counts.get(pid, 0) + 1
                else:
                    running_counts[pid] = running_counts.get(pid, 0) + 1

        results = []
        for desc in descriptors:
            pid = desc["provider_id"]
            accs = by_provider.get(pid, [])
            preset = FREE_TIER_PRESETS.get(pid, {})
            results.append(
                {
                    **desc,
                    "state": self.provider_state(pid),
                    "account_count": len(accs),
                    "enabled_account_count": sum(
                        1 for a in accs if a["effective_status"] == "enabled"
                    ),
                    "active_sandboxes": running_counts.get(pid, 0),
                    "idle_sandboxes": idle_counts.get(pid, 0),
                    "paused_sandboxes": paused_counts.get(pid, 0),
                    "saved_vm_limit": int(preset.get("saved_vm_limit") or 0),
                    "free_tier_hint": preset.get("label") or desc.get("free_tier_summary") or "",
                }
            )
        return results

    # ------------------------------------------------------------------
    # 候选选取、冷却、严格归属解析与并发创建锁
    # ------------------------------------------------------------------

    def get_internal_account(self, account_id: str) -> dict | None:
        return self._build_accounts_map().get(str(account_id or ""))

    def creation_lock(self, key_id: str) -> asyncio.Lock:
        if key_id in self.key_pool._keys:
            return self.key_pool.creation_lock(key_id)
        lock = self._creation_locks.get(key_id)
        if lock is None:
            lock = asyncio.Lock()
            self._creation_locks[key_id] = lock
        return lock

    async def candidates_for_account(self, account_id: str) -> list[dict]:
        """为指定账号返回按轮询顺序排列的可用凭据。"""
        acc = self.get_internal_account(account_id)
        if not acc:
            return []
        if acc["state"] in ("disabled", "draining", "exhausted"):
            return []
        creds = acc.get("credentials") or []
        if not creds:
            return []

        if account_id == LEGACY_E2B_ACCOUNT_ID and self.key_pool.has_keys:
            try:
                raw_candidates = await self.key_pool.candidates()
            except Exception:
                raw_candidates = []
            now = time.monotonic()
            legacy_results = []
            for key_id, secret in raw_candidates:
                cred_info = {"fingerprint": key_id}
                if self._cred_cooldown_remaining(account_id, cred_info, now) > 0:
                    continue
                legacy_results.append(
                    {
                        "provider_id": acc["provider_id"],
                        "account_id": account_id,
                        "key_id": key_id,
                        "api_key": secret,
                        "options": copy.deepcopy(acc["options"]),
                        "lane": acc["lane"],
                        "priority": acc["priority"],
                    }
                )
            return legacy_results

        now = time.monotonic()
        async with self._rr_lock:
            start = self._rr_cursors.get(account_id, 0) % len(creds)
            ordered = creds[start:] + creds[:start]
            usable = [
                c for c in ordered
                if not c.get("retired") and self._cred_cooldown_remaining(account_id, c, now) <= 0
            ]
            if usable:
                first_fp = usable[0]["fingerprint"]
                idx = next((i for i, c in enumerate(creds) if c["fingerprint"] == first_fp), 0)
                self._rr_cursors[account_id] = (idx + 1) % len(creds)

        return [
            {
                "provider_id": acc["provider_id"],
                "account_id": account_id,
                "key_id": c["fingerprint"],
                "api_key": c["secret"],
                "options": copy.deepcopy(acc["options"]),
                "lane": acc["lane"],
                "priority": acc["priority"],
            }
            for c in usable
        ]

    def ensure_credential_available(self, account_id: str, key_id: str, *, provider_id: str):
        acc = self.get_internal_account(account_id)
        if not acc or acc["provider_id"] != provider_id:
            raise KeyInCooldownError("Account does not belong to the selected provider.")
        if acc["state"] in ("disabled", "draining", "exhausted"):
            raise KeyInCooldownError("Account stopped allocation while waiting.")
        if account_id == LEGACY_E2B_ACCOUNT_ID and key_id in self.key_pool._keys:
            self.key_pool.ensure_available(key_id)
            return
        cred = next((c for c in acc.get("credentials", ()) if c["fingerprint"] == key_id), None)
        if not cred or cred.get("retired"):
            raise KeyInCooldownError("Credential stopped allocation while waiting.")
        if self._cred_cooldown_remaining(account_id, cred, time.monotonic()) > 0:
            raise KeyInCooldownError("Credential entered cooldown while waiting.")

    def reject(self, account_id: str, key_id: str, status: int | None):
        cooldown = 60 if status == 429 else 300
        self._cooldown_until[f"{account_id}:{key_id}"] = time.monotonic() + cooldown
        if key_id in self.key_pool._keys:
            self.key_pool.reject(key_id, status)

    def resolve_owner(
        self,
        *,
        provider_id: str = "",
        account_id: str = "",
        key_id: str = "",
        accounts=None,
    ) -> tuple[str, dict, str, str]:
        """严格解析既有沙箱所属账号与凭据；严禁静默切号。"""
        if accounts is None:
            accounts = self._build_accounts_map()
        pid = str(provider_id or "e2b")

        if account_id:
            if account_id == LEGACY_E2B_ACCOUNT_ID:
                if pid != "e2b":
                    raise RuntimeError("Sandbox provider and account do not match.")
                overlay = accounts.get(LEGACY_E2B_ACCOUNT_ID, {})
                return (
                    self.key_pool.resolve(key_id or None),
                    copy.deepcopy(overlay.get("options") or {}),
                    LEGACY_E2B_ACCOUNT_ID,
                    key_id,
                )
            acc = accounts.get(account_id)
            if acc is None:
                raise RuntimeError(
                    "The account bound to this sandbox is no longer configured. "
                    "Restore the account or explicitly destroy the sandbox."
                )
            if acc["provider_id"] != pid:
                raise RuntimeError("Sandbox provider and account do not match.")
            creds = acc.get("credentials") or []
            if key_id:
                match = next(
                    (c for c in creds if c["fingerprint"] == key_id or c["cred_id"] == key_id),
                    None,
                )
                if match:
                    return match["secret"], copy.deepcopy(acc["options"]), acc["account_id"], match["fingerprint"]
                raise RuntimeError(
                    "The credential bound to this sandbox is no longer configured. "
                    "Restore the original credential or explicitly destroy the sandbox."
                )
            pick = next((c for c in creds if not c.get("retired")), creds[0] if creds else None)
            if not pick:
                raise RuntimeError(f"Account '{acc['alias']}' has no configured credentials.")
            return pick["secret"], copy.deepcopy(acc["options"]), acc["account_id"], pick["fingerprint"]

        # 未显式记录 account_id（历史旧会话或单测直接传 key_id）
        if pid in ("", "e2b") and (key_id in self.key_pool._keys or (not key_id and self.key_pool.legacy_id)):
            resolved_key = self.key_pool.resolve(key_id)
            eff_key_id = key_id or self.key_pool.legacy_id
            overlay = accounts.get(LEGACY_E2B_ACCOUNT_ID, {})
            return resolved_key, copy.deepcopy(overlay.get("options") or {}), LEGACY_E2B_ACCOUNT_ID, eff_key_id

        # 扫描同供应商账号精确匹配 key_id（绝不无主猜测单键池归属）
        if key_id:
            for acc in accounts.values():
                if acc["provider_id"] != pid:
                    continue
                for cred in acc.get("credentials") or ():
                    if cred["fingerprint"] == key_id or cred["cred_id"] == key_id:
                        return cred["secret"], copy.deepcopy(acc["options"]), acc["account_id"], cred["fingerprint"]

        if not key_id and pid in ("", "e2b"):
            resolved = self.key_pool.resolve(None)
            return resolved, {}, LEGACY_E2B_ACCOUNT_ID, self.key_pool.legacy_id

        raise RuntimeError(
            "The API Key bound to this sandbox is no longer configured. "
            "Restore the original Key or explicitly destroy the sandbox."
        )

    def inventory_targets(self) -> list[dict]:
        """收集供 CloudCheck 多云扫描的全部可用账号与去重凭据。"""
        targets = []
        seen_fp_by_provider = set()
        for acc in self._build_accounts_map().values():
            pid = acc["provider_id"]
            if self.provider_state(pid) == "disabled" or acc["state"] == "disabled":
                continue
            prov = self.registry.get(pid)
            if prov is None or not prov.is_available():
                continue
            for cred in acc.get("credentials") or ():
                fp = cred["fingerprint"]
                if not cred.get("secret"):
                    continue
                dedupe = (pid, acc["account_id"], fp)
                if dedupe in seen_fp_by_provider:
                    continue
                seen_fp_by_provider.add(dedupe)
                targets.append(
                    {
                        "provider_id": pid,
                        "account_id": acc["account_id"],
                        "alias": acc["alias"],
                        "key_id": fp,
                        "api_key": cred["secret"],
                        "options": copy.deepcopy(acc["options"]),
                    }
                )
        return targets

    # ------------------------------------------------------------------
    # 管理面板增删改查与账本记录
    # ------------------------------------------------------------------

    def save_account(
        self,
        *,
        provider_id: str,
        alias: str,
        account_id: str = "",
        lane: str = "free",
        priority: int = 100,
        state: str = "enabled",
        billing_mode: str = "free_tier",
        options: dict | None = None,
        api_key: str = "",
        key_alias: str = "",
    ) -> dict:
        if self.registry.get(provider_id) is None:
            raise ValueError("供应商未注册。")
        acc_id = str(account_id or "").strip() or f"acc_{provider_id}_{uuid.uuid4().hex[:10]}"
        lane_val = lane if lane in VALID_LANES else "free"
        state_val = state if state in VALID_ACCOUNT_STATES else "enabled"
        prio_val = _safe_int(priority, 100, minimum=1, maximum=9999)
        clean_opts = _normalize_options(options)

        # 保护遗留/校准选项字段
        existing = self.usage.list_provider_accounts()
        prev = next((row for row in existing if row["account_id"] == acc_id), None)
        if prev:
            if prev["provider_id"] != provider_id:
                raise ValueError("已有账号不可更换供应商，请新建账号。")
            for protected_key in ("calibrated_month", "calibrated_spent", "calibrated_total_usd"):
                if protected_key in prev["options"] and protected_key not in clean_opts:
                    clean_opts[protected_key] = prev["options"][protected_key]

        if acc_id == LEGACY_E2B_ACCOUNT_ID and provider_id != "e2b":
            raise ValueError("遗留 E2B 池不可变更供应商类型。")

        self.usage.upsert_provider_account(
            account_id=acc_id,
            provider_id=provider_id,
            alias=_clean_alias(alias) or acc_id,
            state=state_val,
            priority=prio_val,
            lane=lane_val,
            options=clean_opts,
            billing_mode=str(billing_mode or "free_tier"),
        )
        secret_text = str(api_key or "").strip()
        if secret_text:
            self.add_credential(account_id=acc_id, secret=secret_text, alias=key_alias)
        return self.get_internal_account(acc_id) or {"account_id": acc_id, "provider_id": provider_id}

    def _check_not_bound(self, acc, sandbox_sessions, credential=None):
        """在同一事件循环内检查并删除；创建锁覆盖写入 starting 记录前的等待窗口。"""
        creds = [credential] if credential else acc["credentials"]
        keys = {key for c in creds for key in (c["fingerprint"], c["cred_id"])}
        if any(self.creation_lock(c["fingerprint"]).locked() for c in creds):
            raise ResourceInUseError("沙箱正在创建，请稍后再试。")
        for meta in sandbox_sessions.values():
            account_id = meta.get("account_id")
            key = meta.get("key_id")
            if account_id == acc["account_id"]:
                if not credential or not key or key in keys:
                    raise ResourceInUseError("仍有会话绑定此账号或凭据，请先清理对应沙箱。")
            elif not account_id and meta.get("provider_id") == acc["provider_id"] and key in keys:
                raise ResourceInUseError("仍有旧会话绑定此凭据，请先清理对应沙箱。")

    def delete_account(self, account_id: str, *, sandbox_sessions: dict):
        acc_id = str(account_id or "").strip()
        if not acc_id or acc_id == LEGACY_E2B_ACCOUNT_ID:
            raise ValueError("遗留主账号池请在插件配置中管理。")
        acc = self.get_internal_account(acc_id)
        if acc and acc.get("source") == "config":
            raise ValueError("静态配置中声明的账号请在插件配置中删除，或将其设为停用。")
        if acc is None:
            raise ValueError("目标账号不存在。")
        self._check_not_bound(acc, sandbox_sessions)
        if f"account:{acc_id}" in self.usage.load_group_policies().values():
            raise ResourceInUseError("仍有群聊绑定此账号，请先调整群聊规则。")
        self.usage.delete_provider_account(acc_id)

    def add_credential(self, *, account_id: str, secret: str, alias: str = "") -> str:
        acc_id = str(account_id or "").strip()
        acc = self.get_internal_account(acc_id)
        if acc is None:
            raise ValueError("目标账号不存在。")
        if acc.get("readonly_keys"):
            raise ValueError("遗留或静态配置账号的密钥请在插件配置中修改。")
        clean_secret = str(secret or "").strip()
        if not clean_secret:
            raise ValueError("凭据密钥不能为空。")
        fp = self.fingerprint(clean_secret)
        existing = next(
            (row for row in self.usage.list_account_credentials(acc_id) if row["fingerprint"] == fp),
            None,
        )
        cred_id = existing["cred_id"] if existing else f"cred_{uuid.uuid4().hex[:12]}"
        self.usage.add_account_credential(
            cred_id=cred_id,
            account_id=acc_id,
            secret=clean_secret,
            fingerprint=fp,
            alias=_clean_alias(alias),
        )
        return cred_id

    def remove_credential(self, *, account_id: str, cred_id: str, sandbox_sessions: dict):
        acc = self.get_internal_account(account_id)
        if acc is None or acc.get("readonly_keys"):
            raise ValueError("该账号凭据不支持在控制台删除。")
        credential = next((c for c in acc["credentials"] if c["cred_id"] == cred_id), None)
        if credential is None:
            raise KeyError("目标凭据不属于该账号。")
        self._check_not_bound(acc, sandbox_sessions, credential)
        self.usage.remove_account_credential(account_id, cred_id)

    def update_credential(self, *, account_id: str, cred_id: str, alias=None, retired=None):
        """更新动态账号下单把凭据的备注名称或启停状态。"""
        acc = self.get_internal_account(account_id)
        if acc is None:
            raise ValueError("目标账号不存在。")
        if acc.get("readonly_keys"):
            raise ValueError("遗留或静态配置账号的密钥请在插件配置中修改。")
        existing = next(
            (row for row in self.usage.list_account_credentials(account_id) if row["cred_id"] == str(cred_id)),
            None,
        )
        if existing is None:
            raise ValueError("目标凭据不存在。")
        if alias is not None:
            self.usage.rename_account_credential(cred_id, _clean_alias(alias))
        if retired is not None:
            self.usage.set_credential_retired(cred_id, bool(retired))

    def record_credential_health(
        self,
        account_id: str,
        fingerprint: str,
        *,
        ok: bool,
        latency_ms: int | None = None,
        error: str = "",
    ):
        """在内存中缓存单把凭据最近一次测活的连通性与延迟结果。"""
        if not account_id or not fingerprint:
            return
        self._cred_health[f"{account_id}:{fingerprint}"] = {
            "ok": bool(ok),
            "latency_ms": int(latency_ms) if isinstance(latency_ms, (int, float)) and latency_ms >= 0 else None,
            "error": self.redact(error)[:160] if error else "",
            "checked_at": time.time(),
        }

    def calibrate_quota(self, account_id: str, remaining_usd):
        acc = self.get_internal_account(account_id)
        if acc is None:
            raise ValueError("目标账号不存在。")
        # 为仅存在于内存/config 的账号建立覆盖行以便持久保存校准额度
        existing_rows = {row["account_id"]: row for row in self.usage.list_provider_accounts()}
        opts = dict(acc.get("options") or {})
        if remaining_usd is None or remaining_usd == "":
            opts.pop("calibrated_month", None)
            opts.pop("calibrated_spent", None)
            opts.pop("calibrated_total_usd", None)
            val = None
        else:
            val = _safe_float(remaining_usd)
            if val is None or val < 0:
                raise ValueError("校准余额必须为非负数字。")
            month_usage = self.usage.get_account_monthly_usage(account_id).get(account_id, {})
            opts["calibrated_month"] = self.usage.month_key()
            opts["calibrated_spent"] = float(month_usage.get("estimated_cost_usd") or 0.0)
            opts["calibrated_total_usd"] = float(
                self.usage.get_account_lifetime_cost(account_id).get(account_id, opts["calibrated_spent"])
            )
        if account_id not in existing_rows:
            self.usage.upsert_provider_account(
                account_id=account_id,
                provider_id=acc["provider_id"],
                alias=acc["alias"],
                state=acc["state"],
                priority=acc["priority"],
                lane=acc["lane"],
                options=opts,
                billing_mode=acc["billing_mode"],
            )
        else:
            self.usage.upsert_provider_account(
                account_id=account_id,
                provider_id=acc["provider_id"],
                alias=acc["alias"],
                state=acc["state"],
                priority=acc["priority"],
                lane=acc["lane"],
                options=opts,
                billing_mode=acc["billing_mode"],
            )
        self.usage.calibrate_account_quota(account_id, val)

    def record_health(
        self,
        account_id: str,
        *,
        ok: bool,
        error: str = "",
        quota_payload: dict | None = None,
    ):
        acc = self.get_internal_account(account_id)
        if acc is None:
            return
        existing_rows = {row["account_id"] for row in self.usage.list_provider_accounts()}
        if account_id not in existing_rows:
            self.usage.upsert_provider_account(
                account_id=account_id,
                provider_id=acc["provider_id"],
                alias=acc["alias"],
                state=acc["state"],
                priority=acc["priority"],
                lane=acc["lane"],
                options=acc["options"],
                billing_mode=acc["billing_mode"],
            )
        # 测活可能只返回实例数或延迟，不得清除既有官方金额。
        quota = dict(acc.get("last_quota") or {})
        if ok and quota_payload:
            if any(k in quota_payload for k in ("fleet_counts", "saved_count")):
                for k in ("fleet_counts", "saved_count", "running_count", "paused_count"):
                    quota.pop(k, None)
            quota.update({k: v for k, v in quota_payload.items() if v is not None})
        self.usage.update_account_health(
            account_id,
            ok=ok,
            error=self.redact(error) if error else "",
            quota_payload=quota,
        )

    def record_call_usage(self, account_id: str):
        if account_id:
            self.usage.record_account_usage(account_id, calls=1)

    def record_runtime_usage(self, account_id: str, provider_id: str, seconds: float):
        if not account_id or seconds <= 0:
            return
        account = self.get_internal_account(account_id) or {"provider_id": provider_id}
        eff_rate = self._hourly_rate(account)
        est_cost = float(seconds) * eff_rate / 3600.0 if eff_rate > 0 else 0.0
        self.usage.record_account_usage(
            account_id,
            runtime_seconds=float(seconds),
            estimated_cost_usd=est_cost,
        )
