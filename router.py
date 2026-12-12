"""多云沙箱路由调度器：支持免费优先、优先级、轮询、最低负载、付费保护阀与群策略。"""

import copy
import time

from .constants import INACTIVE_SESSION_STATES
from .utils import config_get

ROUTING_STRATEGIES = ("free_first", "priority", "round_robin", "least_loaded")


class SandboxRouter:
    """根据全局策略、供应商状态、额度与群聊偏好筛选新建沙箱的候选供应链。"""

    def __init__(self, config, usage, registry, pool):
        self.config = config
        self.usage = usage
        self.registry = registry
        self.pool = pool
        self._rr_cursor = 0

    def get_routing_config(self) -> dict:
        stored_strategy = self.usage.setting("routing_strategy", "")
        cfg_strategy = str(config_get(self.config, "routing_strategy", "free_first") or "free_first").strip()
        strategy = stored_strategy or cfg_strategy
        if strategy not in ROUTING_STRATEGIES:
            strategy = "free_first"

        stored_paid = self.usage.setting("allow_paid_fallback", "")
        if stored_paid in ("0", "1"):
            allow_paid = stored_paid == "1"
        else:
            allow_paid = bool(config_get(self.config, "allow_paid_fallback", False))

        return {
            "strategy": strategy,
            "allow_paid_fallback": allow_paid,
        }

    def set_routing_config(self, *, strategy: str, allow_paid_fallback: bool):
        if strategy not in ROUTING_STRATEGIES:
            raise ValueError("不支持的调度策略。")
        with self.usage.db:
            self.usage.set_setting("routing_strategy", strategy)
            self.usage.set_setting("allow_paid_fallback", "1" if allow_paid_fallback else "0")
        return self.get_routing_config()

    @staticmethod
    def parse_policy(policy: str) -> tuple[str, str]:
        """解析群聊供应商偏好，返回 (约束类型, 目标值)。"""
        text = str(policy or "").strip()
        if not text or text in ("inherit", "auto"):
            return "auto", ""
        if text.startswith("provider:"):
            return "provider", text.partition(":")[2].strip()
        if text.startswith("account:"):
            return "account", text.partition(":")[2].strip()
        return "provider", text

    @staticmethod
    def _active_loads(sandbox_sessions: dict | None) -> dict[str, int]:
        loads: dict[str, int] = {}
        if not isinstance(sandbox_sessions, dict):
            return loads
        for meta in sandbox_sessions.values():
            if not isinstance(meta, dict):
                continue
            if meta.get("status") not in INACTIVE_SESSION_STATES:
                acc_id = str(meta.get("account_id") or "")
                if not acc_id and meta.get("provider_id") in (None, "", "e2b"):
                    acc_id = "e2b_legacy"
                if acc_id:
                    loads[acc_id] = loads.get(acc_id, 0) + 1
        return loads

    def _evaluate_candidates(
        self,
        *,
        group_policy: str = "",
        sandbox_sessions: dict | None = None,
        mutate_cursor: bool = False,
    ) -> tuple[list[dict], list[dict], dict]:
        routing = self.get_routing_config()
        strategy = routing["strategy"]
        allow_paid = routing["allow_paid_fallback"]
        policy_kind, policy_target = self.parse_policy(group_policy)

        accounts = self.pool.list_accounts(sandbox_sessions=sandbox_sessions)
        loads = self._active_loads(sandbox_sessions)
        now = time.monotonic()

        eligible = []
        rejected = []

        for acc in accounts:
            pid = acc["provider_id"]
            acc_id = acc["account_id"]
            prov = self.registry.get(pid)
            reason = ""

            if policy_kind == "provider" and pid != policy_target:
                reason = f"群策略指定 {policy_target}"
            elif policy_kind == "account" and acc_id != policy_target:
                reason = f"群策略指定账号 {policy_target}"
            elif prov is None:
                reason = "供应商未注册"
            elif not prov.is_available():
                reason = "依赖未安装"
            elif self.pool.provider_state(pid) == "disabled":
                reason = "供应商已停用"
            elif self.pool.provider_state(pid) == "draining":
                reason = "供应商停新(Draining)"
            elif acc["state"] == "disabled":
                reason = "账号已停用"
            elif acc["state"] == "draining":
                reason = "账号停新(Draining)"
            elif acc["state"] == "exhausted" or acc["quota"].get("exhausted"):
                reason = "额度已耗尽"
            elif acc["lane"] == "paid" and not allow_paid and policy_kind != "account":
                reason = "付费保护锁已开启"
            elif acc["credential_count"] == 0:
                reason = "未配置凭据"
            elif acc["active_credential_count"] == 0:
                reason = "凭据冷却中或已退役"

            if reason:
                rejected.append(
                    {
                        "provider_id": pid,
                        "account_id": acc_id,
                        "alias": acc["alias"],
                        "lane": acc["lane"],
                        "reason": reason,
                    }
                )
                continue

            internal = self.pool.get_internal_account(acc_id)
            if not internal:
                continue
            rem_usd = acc["quota"].get("remaining_usd")
            # remaining_usd 为 None 时按中性排位，确保有限数值的免费账号可准确比较
            rem_score = -float(rem_usd) if rem_usd is not None else 0.0
            eligible.append(
                {
                    "account": acc,
                    "internal": internal,
                    "load": loads.get(acc_id, 0),
                    "rem_score": rem_score,
                    "has_numeric_quota": 0 if rem_usd is not None else 1,
                    "now": now,
                }
            )

        if strategy == "free_first":
            eligible.sort(
                key=lambda item: (
                    0 if item["account"]["lane"] == "free" else 1,
                    item["account"]["priority"],
                    item["has_numeric_quota"],
                    item["rem_score"],
                    item["load"],
                    item["account"]["account_id"],
                )
            )
        elif strategy == "priority":
            eligible.sort(
                key=lambda item: (
                    item["account"]["priority"],
                    item["load"],
                    item["account"]["account_id"],
                )
            )
        elif strategy == "least_loaded":
            eligible.sort(
                key=lambda item: (
                    item["load"],
                    item["account"]["priority"],
                    0 if item["account"]["lane"] == "free" else 1,
                    item["account"]["account_id"],
                )
            )
        elif strategy == "round_robin" and eligible:
            start = self._rr_cursor % len(eligible)
            eligible = eligible[start:] + eligible[:start]
            if mutate_cursor:
                self._rr_cursor = (self._rr_cursor + 1) % len(eligible)

        return eligible, rejected, routing

    def still_eligible(self, candidate: dict, *, group_policy: str, sandbox_sessions: dict) -> bool:
        """等待期间策略、额度或账号可能变动。复用试算规则，不推进轮询游标。"""
        eligible, _, _ = self._evaluate_candidates(
            group_policy=group_policy, sandbox_sessions=sandbox_sessions,
        )
        return any(
            item["account"]["account_id"] == candidate["account_id"]
            and item["account"]["provider_id"] == candidate["provider_id"]
            and item["internal"]["options"] == candidate["options"]
            for item in eligible
        )

    async def select_candidates(
        self,
        *,
        group_policy: str = "",
        sandbox_sessions: dict | None = None,
    ) -> list[dict]:
        """生成新建沙箱的有序候选凭据链，支持跨账号与跨供应商故障切换。"""
        eligible, _, _ = self._evaluate_candidates(
            group_policy=group_policy,
            sandbox_sessions=sandbox_sessions,
            mutate_cursor=True,
        )
        chain = []
        for item in eligible:
            acc_id = item["account"]["account_id"]
            creds = await self.pool.candidates_for_account(acc_id)
            chain.extend(creds)
        return chain

    def simulate(
        self,
        *,
        group_id: str = "",
        group_policy: str = "",
        sandbox_sessions: dict | None = None,
    ) -> dict:
        """无副作用路由试算，供控制台实时预览命中结果与淘汰原因。"""
        eligible, rejected, routing = self._evaluate_candidates(
            group_policy=group_policy,
            sandbox_sessions=sandbox_sessions,
            mutate_cursor=False,
        )
        selected = None
        if eligible:
            top = eligible[0]["account"]
            selected = {
                "provider_id": top["provider_id"],
                "account_id": top["account_id"],
                "alias": top["alias"],
                "lane": top["lane"],
                "priority": top["priority"],
                "quota_source": top["quota"]["quota_source"],
                "remaining_usd": top["quota"]["remaining_usd"],
                "active_load": eligible[0]["load"],
            }
        backups = [
            {
                "provider_id": x["account"]["provider_id"],
                "account_id": x["account"]["account_id"],
                "alias": x["account"]["alias"],
                "lane": x["account"]["lane"],
                "priority": x["account"]["priority"],
            }
            for x in eligible[1:]
        ]
        return {
            "group": group_id,
            "policy": str(group_policy or "auto"),
            "strategy": routing["strategy"],
            "allow_paid_fallback": routing["allow_paid_fallback"],
            "selected": selected,
            "backups": backups,
            "rejected": copy.deepcopy(rejected),
        }
