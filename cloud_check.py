"""手动只读云端核对与需二次确认的目标级修复。"""

import asyncio
import inspect
import re
import time
from collections import Counter

from astrbot.api import logger

from .constants import PLUGIN_NAME, SANDBOX_API_TIMEOUT
from .providers import ProviderErrorKind
from .utils import invoke_provider_method

_REQUEST_ID = re.compile(r"[0-9a-f]{32}\Z")
# 未确认创建记录在云端无匹配时，需等待超过该宽限期才允许管理员确认清理，避免误删仍在创建途中的实例
UNCONFIRMED_GRACE_SECONDS = 120


class CloudTargetChanged(Exception):
    pass


class CloudCheck:
    def __init__(self, plugin):
        self.plugin = plugin
        self._orphan_providers = {}
        self._orphan_accounts = {}

    @property
    def installation(self):
        return self.plugin._usage.installation_id

    def _classify_error(self, exc, provider_id=None):
        kind = self.plugin._get_provider(provider_id).classify_error(exc)
        if kind == ProviderErrorKind.TIMEOUT:
            return "timeout"
        if kind == ProviderErrorKind.AUTH:
            return "auth"
        if kind == ProviderErrorKind.RATE_LIMITED:
            return "rate_limit"
        if kind == ProviderErrorKind.QUOTA_EXHAUSTED:
            return "quota"
        return "network"

    def _owned(self, info, provider_id=None):
        tags = getattr(info, "metadata", None) or {}
        prov = self.plugin._get_provider(provider_id or getattr(info, "provider_id", None) or "e2b")
        tags = prov.normalize_metadata(tags)
        expected_install = prov.normalize_metadata({"installation": self.installation}).get("installation", self.installation)
        request_id = tags.get("request_id", "")
        return (tags.get("plugin") == PLUGIN_NAME
                and tags.get("installation") == expected_install
                and isinstance(request_id, str) and len(request_id) >= 32
                and _REQUEST_ID.fullmatch(request_id) is not None)

    @staticmethod
    def _state(info, provider):
        value = getattr(info.state, "value", info.state)
        if value == "deployed" and getattr(provider, "automatic_standby", False):
            return value
        return value if value in ("running", "paused") else "unknown"

    def _matches(self, info, meta, provider_id=None):
        tags = getattr(info, "metadata", None) or {}
        pid = provider_id or self.plugin._session_provider_id(meta)
        prov = self.plugin._get_provider(pid)
        tags = prov.normalize_metadata(tags)
        expected = prov.normalize_metadata({
            "plugin": PLUGIN_NAME,
            "request_id": meta.get("request_id", ""),
            "installation": self.installation,
        })
        return bool(meta.get("request_id") and tags.get("plugin") == expected.get("plugin", PLUGIN_NAME)
                    and tags.get("request_id") == expected.get("request_id")
                    and tags.get("installation", expected.get("installation")) == expected.get("installation"))

    async def _info(self, key, sandbox_id, provider_id=None, account_id=""):
        provider = self.plugin._get_provider(provider_id)
        opts = self.plugin._sdk_options(key_id=key, account_id=account_id, provider_id=provider.provider_id)
        info = await invoke_provider_method(
            provider.get_info,
            api_key=opts["api_key"],
            sandbox_id=sandbox_id,
            proxy=opts.get("proxy") or "",
            timeout=8,
            options=opts.get("options") or {},
        )
        if info is None:
            return None
        if getattr(info, "sandbox_id", None) != sandbox_id:
            raise CloudTargetChanged
        return info

    async def scan(self):
        plugin = self.plugin
        pool = plugin._key_pool
        resource_pool = getattr(plugin, "_resource_pool", None)
        records = {session: dict(meta) for session, meta in plugin.sandbox_sessions.items()}
        bound_ids = {meta.get("sandbox_id") for meta in records.values() if meta.get("sandbox_id")}
        requests = {meta.get("request_id") for meta in records.values() if meta.get("request_id")}
        duplicates = Counter(meta.get("sandbox_id") for meta in records.values() if meta.get("sandbox_id"))
        semaphore = asyncio.Semaphore(8)
        loop = asyncio.get_running_loop()
        deadline = loop.time() + 22
        now = time.time()

        if resource_pool is not None:
            targets = resource_pool.inventory_targets()
        else:
            targets = [
                {
                    "provider_id": "e2b",
                    "account_id": "e2b_legacy",
                    "key_id": key,
                    "api_key": pool._keys[key],
                    "options": {},
                }
                for key in pool._order
            ]

        async def inventory(target):
            pid = target["provider_id"]
            key = target["key_id"]
            acc_id = target["account_id"]
            provider = plugin._get_provider(pid)
            if not provider.is_available() or not provider.capabilities.inventory_list:
                reason = "sdk_unavailable" if not provider.is_available() else "provider_unsupported"
                return pid, acc_id, key, {}, False, reason
            async with semaphore:
                remaining = min(8, deadline - loop.time())
                if remaining <= 0:
                    return pid, acc_id, key, {}, False, "timeout"
                try:
                    inv_fn = plugin._cloud_inventory
                    sig_params = inspect.signature(inv_fn).parameters
                    if "provider_id" in sig_params or any(
                        p.kind == inspect.Parameter.VAR_KEYWORD for p in sig_params.values()
                    ):
                        coro = inv_fn(
                            key, {}, provider_id=pid, account_id=acc_id, options=target.get("options") or {}
                        )
                    else:
                        coro = inv_fn(key, {})
                    found, complete = await asyncio.wait_for(coro, timeout=remaining)
                    return pid, acc_id, key, {box.sandbox_id: box for box in found}, complete, ("" if complete else "truncated")
                except Exception as exc:
                    reason = self._classify_error(exc, provider_id=pid)
                    logger.warning(f"[E2B] Cloud check inventory failed ({pid}): {type(exc).__name__} ({reason})")
                    return pid, acc_id, key, {}, False, reason

        inventories = await asyncio.gather(*(inventory(t) for t in targets))
        per_pair = {(pid, key): (boxes, complete) for pid, _, key, boxes, complete, _ in inventories}
        per_key = {key: (boxes, complete) for _, _, key, boxes, complete, _ in inventories}
        known_key_set = {t["key_id"] for t in targets} | set(pool._order)
        incomplete_reasons = {
            key: reason
            for pid, _, key, _, complete, reason in inventories
            if not complete and reason != "provider_unsupported"
        }

        async def inspect_local(session, meta):
            key, sandbox_id = meta.get("key_id"), meta.get("sandbox_id")
            provider_id = plugin._session_provider_id(meta)
            account_id = meta.get("account_id") or ""
            provider = plugin._get_provider(provider_id)
            pair_entry = per_pair.get((provider_id, key)) or per_key.get(key)
            if not sandbox_id:
                if not provider.capabilities.inventory_list:
                    return ("unverified", session, key, "", "provider_unsupported", None)
                if pair_entry is None:
                    return ("key_missing", session, key, sandbox_id, "", None)
                boxes, complete = pair_entry
                matching = [box for box in boxes.values() if self._matches(box, meta, provider_id=provider_id)]
                if (complete and len(matching) == 1 and matching[0].sandbox_id not in bound_ids
                        and self._state(matching[0], provider) != "unknown"):
                    box = matching[0]
                    return ("unconfirmed", session, key, box.sandbox_id, self._state(box, provider), meta)
                created_at = meta.get("created_at", 0)
                if (complete and not matching and meta.get("request_id")
                        and isinstance(created_at, (int, float)) and created_at > 0
                        and now - created_at >= UNCONFIRMED_GRACE_SECONDS):
                    return ("unconfirmed_missing", session, key, "", "", meta)
                return ("unverified", session, key, "", "", None)

            if pair_entry is None and key not in known_key_set:
                return ("key_missing", session, key, sandbox_id, "", None)
            if sandbox_id and duplicates[sandbox_id] > 1:
                return ("unverified", session, key, sandbox_id, "", None)
            boxes = pair_entry[0] if pair_entry is not None else {}
            info = boxes.get(sandbox_id) if provider.capabilities.inventory_list else None
            if info is None:
                async with semaphore:
                    remaining = min(8, deadline - loop.time())
                    if remaining <= 0:
                        return ("unverified", session, key, sandbox_id, "", None)
                    try:
                        info = await asyncio.wait_for(
                            self._info(key, sandbox_id, provider_id=provider_id, account_id=account_id),
                            timeout=remaining,
                        )
                    except Exception as exc:
                        logger.warning(f"[E2B] Cloud check get_info failed: {type(exc).__name__}")
                        return ("unverified", session, key, sandbox_id, "", None)
            if info is None:
                return ("expired", session, key, sandbox_id, "", meta)
            if meta.get("request_id") and not self._matches(info, meta, provider_id=provider_id):
                return ("unverified", session, key, sandbox_id, "", None)
            state = self._state(info, provider)
            if state == "unknown":
                return ("unverified", session, key, sandbox_id, state, None)
            # DEPLOYED 只能核实实例仍存在，不能与本地执行或空闲状态作比较。
            if state == "deployed":
                return None
            if state != meta.get("status"):
                return ("mismatch", session, key, sandbox_id, state, meta)
            return None

        findings = await asyncio.gather(*(inspect_local(session, meta) for session, meta in records.items()))
        seen = set()
        self._orphan_providers.clear()
        self._orphan_accounts.clear()
        for pid, acc_id, key, boxes, _, _ in inventories:
            provider = plugin._get_provider(pid)
            for sandbox_id, info in boxes.items():
                if sandbox_id in bound_ids or (pid, sandbox_id) in seen or not self._owned(info, provider_id=pid) or self._state(info, provider) == "unknown":
                    continue
                norm_meta = provider.normalize_metadata(getattr(info, "metadata", None))
                request = norm_meta.get("request_id", "")
                if request in requests:
                    continue
                seen.add((pid, sandbox_id))
                eff_pid = getattr(info, "provider_id", pid) or pid
                self._orphan_providers[(key, sandbox_id)] = eff_pid
                self._orphan_accounts[(key, sandbox_id)] = acc_id
                findings.append(("orphan", "", key, sandbox_id, self._state(info, provider), request))
        return (
            [row for row in findings if row is not None],
            [key for _, _, key, _, complete, reason in inventories if not complete and reason != "provider_unsupported"],
            incomplete_reasons,
            {key for _, _, key, boxes, complete, _ in inventories if complete and not boxes},
        )

    async def repair(self, finding):
        kind, session, key, sandbox_id, expected_state, target = finding
        if kind == "orphan":
            orphan_provider_id = self._orphan_providers.get((key, sandbox_id), "e2b")
            orphan_account_id = self._orphan_accounts.get((key, sandbox_id), "")
            provider = self.plugin._get_provider(orphan_provider_id)
            info = await self._info(key, sandbox_id, provider_id=provider.provider_id, account_id=orphan_account_id)
            norm_meta = provider.normalize_metadata(getattr(info, "metadata", None)) if info is not None else {}
            if (info is None or not self._owned(info, provider_id=provider.provider_id)
                    or norm_meta.get("request_id") != provider.normalize_metadata({"request_id": target}).get("request_id")
                    or self._state(info, provider) != expected_state or self._is_bound(sandbox_id, target)):
                raise CloudTargetChanged
            opts = self.plugin._sdk_options(key_id=key, account_id=orphan_account_id, provider_id=provider.provider_id)
            await invoke_provider_method(
                provider.kill_by_id,
                api_key=opts["api_key"],
                sandbox_id=sandbox_id,
                proxy=opts.get("proxy") or "",
                options=opts.get("options") or {},
            )
            return

        plugin = self.plugin
        async with plugin._session_operation(session):
            if plugin.sandbox_sessions.get(session) != target:
                raise CloudTargetChanged
            provider_id = plugin._session_provider_id(target)
            account_id = target.get("account_id") or "" if isinstance(target, dict) else ""
            if kind == "unconfirmed_missing":
                request_id = target.get("request_id") if isinstance(target, dict) else ""
                if not request_id or target.get("sandbox_id"):
                    raise CloudTargetChanged
                matches, complete = await asyncio.wait_for(
                    plugin._cloud_inventory(key, {"request_id": request_id}, provider_id=provider_id, account_id=account_id),
                    SANDBOX_API_TIMEOUT,
                )
                if not complete or matches or plugin.sandbox_sessions.get(session) != target:
                    raise CloudTargetChanged
                plugin._delete_sandbox_session(session, require_persist=True)
                plugin._evict_session_memory_cache(session)
                await plugin._capacity.release(session)
                return
            info = await self._info(key, sandbox_id, provider_id=provider_id, account_id=account_id)
            meta = plugin.sandbox_sessions.get(session)
            if meta != target or self._is_bound(sandbox_id, meta.get("request_id"), except_session=session):
                raise CloudTargetChanged
            if kind == "expired" and info is None:
                plugin._delete_sandbox_session(session, require_persist=True)
                plugin._evict_session_memory_cache(session)
                await plugin._capacity.release(session)
                return
            provider = plugin._get_provider(provider_id)
            if (info is None or self._state(info, provider) != expected_state or expected_state == "unknown"
                    or (meta.get("request_id") and not self._matches(info, meta, provider_id=provider_id))):
                raise CloudTargetChanged
            await plugin._apply_cloud_state(session, info, require_persist=True)

    def _is_bound(self, sandbox_id, request, except_session=""):
        return any(session != except_session and (meta.get("sandbox_id") == sandbox_id
                   or (request and meta.get("request_id") == request))
                   for session, meta in self.plugin.sandbox_sessions.items())
