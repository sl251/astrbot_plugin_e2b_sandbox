"""手动只读云端核对与需二次确认的目标级修复。"""

import asyncio
import re
import time
from collections import Counter

from astrbot.api import logger

from .constants import PLUGIN_NAME, SANDBOX_API_TIMEOUT
from .providers import ProviderErrorKind

_REQUEST_ID = re.compile(r"[0-9a-f]{32}\Z")
# 未确认创建记录在云端无匹配时，需等待超过该宽限期才允许管理员确认清理，避免误删仍在创建途中的实例
UNCONFIRMED_GRACE_SECONDS = 120


class CloudTargetChanged(Exception):
    pass


class CloudCheck:
    def __init__(self, plugin):
        self.plugin = plugin
        self._orphan_providers = {}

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

    def _owned(self, info):
        tags = getattr(info, "metadata", None) or {}
        request_id = tags.get("request_id", "")
        return (tags.get("plugin") == PLUGIN_NAME
                and tags.get("installation") == self.installation
                and isinstance(request_id, str) and _REQUEST_ID.fullmatch(request_id) is not None)

    @staticmethod
    def _state(info):
        value = getattr(info.state, "value", info.state)
        return value if value in ("running", "paused") else "unknown"

    def _matches(self, info, meta):
        tags = getattr(info, "metadata", None) or {}
        return bool(meta.get("request_id") and tags.get("plugin") == PLUGIN_NAME
                    and tags.get("request_id") == meta["request_id"]
                    and tags.get("installation", self.installation) == self.installation)

    async def _info(self, key, sandbox_id, provider_id=None):
        provider = self.plugin._get_provider(provider_id)
        opts = self.plugin._sdk_options(key_id=key)
        info = await provider.get_info(
            api_key=opts["api_key"],
            sandbox_id=sandbox_id,
            proxy=opts.get("proxy") or "",
            timeout=8,
        )
        if info is None:
            return None
        if getattr(info, "sandbox_id", None) != sandbox_id:
            raise CloudTargetChanged
        return info

    async def scan(self):
        plugin = self.plugin
        pool = plugin._key_pool
        records = {session: dict(meta) for session, meta in plugin.sandbox_sessions.items()}
        bound_ids = {meta.get("sandbox_id") for meta in records.values() if meta.get("sandbox_id")}
        requests = {meta.get("request_id") for meta in records.values() if meta.get("request_id")}
        duplicates = Counter(meta.get("sandbox_id") for meta in records.values() if meta.get("sandbox_id"))
        semaphore = asyncio.Semaphore(8)
        loop = asyncio.get_running_loop()
        deadline = loop.time() + 22
        now = time.time()
        default_provider = plugin._get_provider("e2b")
        has_list = bool(
            default_provider.is_available() and default_provider.capabilities.inventory_list
        )
        if not has_list and pool._order:
            logger.warning("[E2B] Cloud check inventory skipped: E2B SDK list/query API is unavailable.")

        async def inventory(key):
            if not has_list:
                return key, {}, False, "sdk_unavailable"
            async with semaphore:
                remaining = min(8, deadline - loop.time())
                if remaining <= 0:
                    return key, {}, False, "timeout"
                try:
                    found, complete = await asyncio.wait_for(plugin._cloud_inventory(key, {}), timeout=remaining)
                    return key, {box.sandbox_id: box for box in found}, complete, ("" if complete else "truncated")
                except Exception as exc:
                    reason = self._classify_error(exc)
                    logger.warning(f"[E2B] Cloud check inventory failed: {type(exc).__name__} ({reason})")
                    return key, {}, False, reason

        inventories = await asyncio.gather(*(inventory(key) for key in pool._order))
        per_key = {key: (boxes, complete) for key, boxes, complete, _ in inventories}
        incomplete_reasons = {key: reason for key, _, complete, reason in inventories if not complete}

        async def inspect_local(session, meta):
            key, sandbox_id = meta.get("key_id"), meta.get("sandbox_id")
            provider_id = plugin._session_provider_id(meta)
            provider = plugin._get_provider(provider_id)
            if not sandbox_id:
                if not provider.capabilities.inventory_list:
                    return ("unverified", session, key, "", "provider_unsupported", None)
                if key not in per_key:
                    return ("key_missing", session, key, sandbox_id, "", None)
                boxes, complete = per_key[key]
                matching = [box for box in boxes.values() if self._matches(box, meta)]
                if (complete and len(matching) == 1 and matching[0].sandbox_id not in bound_ids
                        and self._state(matching[0]) in ("paused", "running")):
                    box = matching[0]
                    return ("unconfirmed", session, key, box.sandbox_id, self._state(box), meta)
                created_at = meta.get("created_at", 0)
                if (complete and not matching and meta.get("request_id")
                        and isinstance(created_at, (int, float)) and created_at > 0
                        and now - created_at >= UNCONFIRMED_GRACE_SECONDS):
                    return ("unconfirmed_missing", session, key, "", "", meta)
                return ("unverified", session, key, "", "", None)

            if key not in per_key:
                return ("key_missing", session, key, sandbox_id, "", None)
            if sandbox_id and duplicates[sandbox_id] > 1:
                return ("unverified", session, key, sandbox_id, "", None)
            boxes, _ = per_key[key]
            info = boxes.get(sandbox_id) if provider.capabilities.inventory_list else None
            if info is None:
                async with semaphore:
                    remaining = min(8, deadline - loop.time())
                    if remaining <= 0:
                        return ("unverified", session, key, sandbox_id, "", None)
                    try:
                        info = await asyncio.wait_for(
                            self._info(key, sandbox_id, provider_id=provider_id),
                            timeout=remaining,
                        )
                    except Exception as exc:
                        logger.warning(f"[E2B] Cloud check get_info failed: {type(exc).__name__}")
                        return ("unverified", session, key, sandbox_id, "", None)
            if info is None:
                return ("expired", session, key, sandbox_id, "", meta)
            if meta.get("request_id") and not self._matches(info, meta):
                return ("unverified", session, key, sandbox_id, "", None)
            state = self._state(info)
            if state == "unknown":
                return ("unverified", session, key, sandbox_id, state, None)
            if state != meta.get("status"):
                return ("mismatch", session, key, sandbox_id, state, meta)
            return None

        findings = await asyncio.gather(*(inspect_local(session, meta) for session, meta in records.items()))
        seen = set()
        self._orphan_providers.clear()
        for key, boxes, _, _ in inventories:
            for sandbox_id, info in boxes.items():
                if sandbox_id in bound_ids or sandbox_id in seen or not self._owned(info) or self._state(info) == "unknown":
                    continue
                request = info.metadata["request_id"]
                if request in requests:
                    continue
                seen.add(sandbox_id)
                self._orphan_providers[(key, sandbox_id)] = getattr(info, "provider_id", "e2b") or "e2b"
                findings.append(("orphan", "", key, sandbox_id, self._state(info), request))
        return (
            [row for row in findings if row is not None],
            [key for key, _, complete, _ in inventories if not complete],
            incomplete_reasons,
            {key for key, boxes, complete, _ in inventories if complete and not boxes},
        )

    async def repair(self, finding):
        kind, session, key, sandbox_id, expected_state, target = finding
        if kind == "orphan":
            orphan_provider_id = self._orphan_providers.get((key, sandbox_id), "e2b")
            provider = self.plugin._get_provider(orphan_provider_id)
            info = await self._info(key, sandbox_id, provider_id=provider.provider_id)
            if (info is None or not self._owned(info) or info.metadata["request_id"] != target
                    or self._state(info) != expected_state or self._is_bound(sandbox_id, target)):
                raise CloudTargetChanged
            opts = self.plugin._sdk_options(key_id=key)
            await provider.kill_by_id(
                api_key=opts["api_key"],
                sandbox_id=sandbox_id,
                proxy=opts.get("proxy") or "",
            )
            return

        plugin = self.plugin
        async with plugin._session_operation(session):
            if plugin.sandbox_sessions.get(session) != target:
                raise CloudTargetChanged
            provider_id = plugin._session_provider_id(target)
            if kind == "unconfirmed_missing":
                request_id = target.get("request_id") if isinstance(target, dict) else ""
                if not request_id or target.get("sandbox_id"):
                    raise CloudTargetChanged
                matches, complete = await asyncio.wait_for(
                    plugin._cloud_inventory(key, {"request_id": request_id}, provider_id=provider_id),
                    SANDBOX_API_TIMEOUT,
                )
                if not complete or matches or plugin.sandbox_sessions.get(session) != target:
                    raise CloudTargetChanged
                plugin._delete_sandbox_session(session, require_persist=True)
                plugin._evict_session_memory_cache(session)
                await plugin._capacity.release(session)
                return
            info = await self._info(key, sandbox_id, provider_id=provider_id)
            meta = plugin.sandbox_sessions.get(session)
            if meta != target or self._is_bound(sandbox_id, meta.get("request_id"), except_session=session):
                raise CloudTargetChanged
            if kind == "expired" and info is None:
                plugin._delete_sandbox_session(session, require_persist=True)
                plugin._evict_session_memory_cache(session)
                await plugin._capacity.release(session)
                return
            if (info is None or self._state(info) != expected_state or expected_state not in ("running", "paused")
                    or (meta.get("request_id") and not self._matches(info, meta))):
                raise CloudTargetChanged
            await plugin._apply_cloud_state(session, info, require_persist=True)

    def _is_bound(self, sandbox_id, request, except_session=""):
        return any(session != except_session and (meta.get("sandbox_id") == sandbox_id
                   or (request and meta.get("request_id") == request))
                   for session, meta in self.plugin.sandbox_sessions.items())
