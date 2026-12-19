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
            mode = self.usage.setting("paid_mode", "mixed") if stored_paid == "1" else "off"
        else:
            mode = str(config_get(self.config, "paid_mode", "legacy"))
            if mode == "legacy":
                mode = "mixed" if config_get(self.config, "allow_paid_fallback", False) is True else "off"
        if mode not in ("off", "fallback", "mixed"):
            mode = "off"
        return {
            "paid_mode": mode,
            "strategy": strategy,
            "allow_paid_fallback": mode != "off",
        }

    def set_routing_config(self, *, strategy: str, allow_paid_fallback: bool, paid_mode=None):
        if strategy not in ROUTING_STRATEGIES:
            raise ValueError("不支持的调度策略。")
        if paid_mode is None:
            paid_mode = "mixed" if allow_paid_fallback else "off"
        if paid_mode not in ("off", "fallback", "mixed") or (paid_mode != "off") != allow_paid_fallback:
            raise ValueError("付费策略无效。")
        with self.usage.db:
            self.usage.set_setting("routing_strategy", strategy)
            self.usage.set_setting("paid_mode", paid_mode)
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
        accounts=None,
    ) -> tuple[list[dict], list[dict], dict]:
        routing = self.get_routing_config()
        strategy = routing["strategy"]
        allow_paid = routing["allow_paid_fallback"]
        policy_kind, policy_target = self.parse_policy(group_policy)

        if accounts is None:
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
            elif acc["quota"].get("saved_full"):
                reason = "休眠实例已达上限，请先清理"
            elif acc["lane"] == "paid" and not allow_paid and policy_kind != "account":
                reason = "付费保护锁已开启"
            elif acc["credential_count"] == 0:
                reason = "未配置凭据"
            elif acc["active_credential_count"] == 0:
                delays = [c["cooldown_seconds"] for c in acc["credentials"] if not c["retired"]]
                reason = f"凭据冷却中，请在 {min(delays)} 秒后重试" if delays else "凭据均已停用"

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

            rem_usd = acc["quota"].get("remaining_usd")
            # remaining_usd 为 None 时按中性排位，确保有限数值的免费账号可准确比较
            rem_score = -float(rem_usd) if rem_usd is not None else 0.0
            eligible.append(
                {
                    "account": acc,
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
            # 回退模式按分组轮询，避免付费账号数影响免费账号之间的分配比例。
            lanes = ("free", "paid") if routing["paid_mode"] == "fallback" else (None,)
            rotated = []
            for lane in lanes:
                group = [item for item in eligible if lane is None or item["account"]["lane"] == lane]
                if group:
                    start = self._rr_cursor % len(group)
                    rotated.extend(group[start:] + group[:start])
            eligible = rotated
            if mutate_cursor:
                self._rr_cursor += 1

        # 稳定分组，保留免费和付费各自的策略顺序。
        if routing["paid_mode"] == "fallback":
            eligible.sort(key=lambda item: item["account"]["lane"] == "paid")
        return eligible, rejected, routing

    def still_eligible(self, candidate: dict, *, group_policy: str, sandbox_sessions: dict) -> bool:
        """等待期间策略、额度或账号可能变动。复用试算规则，不推进轮询游标。"""
        eligible, _, routing = self._evaluate_candidates(
            group_policy=group_policy, sandbox_sessions=sandbox_sessions,
        )
        # 领取候选后可能改为仅回退，或免费账号刚结束冷却，发请求前重新确认。
        if (candidate["lane"] == "paid" and routing["paid_mode"] == "fallback"
                and any(item["account"]["lane"] == "free" for item in eligible)):
            return False
        return any(
            item["account"]["lane"] == candidate["lane"]
            and item["account"]["account_id"] == candidate["account_id"]
            and item["account"]["provider_id"] == candidate["provider_id"]
            and item["account"]["options"] == candidate["options"]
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

    @staticmethod
    def unavailable_reason(rejected):
        reasons = list(dict.fromkeys(r["reason"] for r in rejected if not r["reason"].startswith("群策略")))
        if not reasons:
            return "未找到匹配的账号，请联系管理员检查绑定。"
        if reasons == ["付费保护锁已开启"]:
            return "仅有付费账号，自动付费已关闭。请联系管理员检查分配策略。"
        if len(reasons) == 1 and reasons[0] in ("账号已停用", "供应商已停用", "额度已耗尽", "未配置凭据"):
            return reasons[0] + "，请联系管理员检查云服务。"
        return "、".join(reasons[:3]) + "。"

    def simulate(
        self,
        *,
        group_id: str = "",
        group_policy: str = "",
        sandbox_sessions: dict | None = None,
        accounts=None,
    ) -> dict:
        """无副作用路由试算，供控制台实时预览命中结果与淘汰原因。"""
        eligible, rejected, routing = self._evaluate_candidates(
            group_policy=group_policy,
            sandbox_sessions=sandbox_sessions,
            mutate_cursor=False, accounts=accounts,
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
            "paid_mode": routing["paid_mode"],
            "policy": str(group_policy or "auto"),
            "strategy": routing["strategy"],
            "allow_paid_fallback": routing["allow_paid_fallback"],
            "selected": selected,
            "backups": backups,
            "rejected": copy.deepcopy(rejected),
        }
