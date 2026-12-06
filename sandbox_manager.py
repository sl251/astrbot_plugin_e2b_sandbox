"""沙箱生命周期管理：创建、重连、空闲自动暂停、到期销毁、异常找回与多 Key 并发创建调度。"""

import asyncio
import inspect
import re
import time
import traceback
import uuid
from contextlib import asynccontextmanager
from datetime import datetime

from astrbot.api import logger
from astrbot.api.event import AstrMessageEvent

from .api_keys import KeyInCooldownError
from .constants import (
    DEFAULT_IDLE_PAUSE_SECONDS,
    DEFAULT_MAX_QUEUE_SIZE,
    DEFAULT_MAX_RUNNING_SANDBOXES,
    DEFAULT_PAUSED_RETENTION_HOURS,
    DEFAULT_PROXY,
    DEFAULT_QUEUE_WAIT_TIMEOUT,
    DEFAULT_SANDBOX_TIMEOUT,
    DEFAULT_SESSION_RETENTION_HOURS,
    DEFAULT_TEMPLATE,
    PLUGIN_NAME,
    SANDBOX_API_TIMEOUT,
)
from .providers import PauseMode, ensure_sandbox_handle
from .resource_pool import FREE_TIER_PRESETS, LEGACY_E2B_ACCOUNT_ID
from .runtime_capacity import SandboxBusyError
from .usage_store import UsageLimitReached
from .utils import config_get, invoke_provider_method


class SandboxManagerMixin:
    async def initialize(self):
        self._start_maintenance()

    async def terminate(self):
        self._stopping = True
        if self._maintenance_task:
            self._maintenance_task.cancel()
            await asyncio.gather(self._maintenance_task, return_exceptions=True)
        # 仅等待已进入会话锁的操作作用域收尾，避免重载时遗漏正在执行代码的运行中沙箱
        if self._operation_completions:
            await asyncio.gather(*tuple(self._operation_completions))
        pending_tasks = self._cleanup_tasks | self._inflight_tasks
        if pending_tasks:
            await asyncio.gather(*pending_tasks, return_exceptions=True)
        # 卸载收尾暂停失败时保留本地持久化记录，确保新实例加载后不会遗忘仍在计费的虚拟机
        for session_id in list(self.sandbox_sessions):
            lock = self._get_session_lock(session_id)
            if lock.locked():
                continue
            async with lock:
                meta = self.sandbox_sessions.get(session_id)
                if not meta:
                    continue
                if self._session_pause_mode(meta) == PauseMode.NONE:
                    try:
                        await self._kill_sandbox_by_id(session_id)
                    except Exception as exc:
                        logger.warning(f"[E2B] Shutdown cleanup failed for {session_id}: {self._key_pool.redact(exc)}")
                else:
                    await self._pause_session_safely(session_id)

    def _session_pause_mode(self, meta: dict, provider=None) -> PauseMode:
        """按会话元数据、账号级 options 覆盖或供应商默认能力读取休眠模式。"""
        raw_mode = str((meta or {}).get("pause_mode") or "").strip()
        if raw_mode:
            try:
                return PauseMode(raw_mode)
            except ValueError:
                pass
        prov = provider or self._get_provider(self._session_provider_id(meta))
        pool = getattr(self, "_resource_pool", None)
        acc_id = str((meta or {}).get("account_id") or "")
        if pool is not None and acc_id and hasattr(prov, "capabilities_for"):
            acc = pool.get_internal_account(acc_id)
            if acc:
                return prov.capabilities_for(acc.get("options")).pause_mode
        return prov.capabilities.pause_mode

    def _start_maintenance(self):
        if not self._stopping and (
            self._maintenance_task is None or self._maintenance_task.done()
        ):
            self._maintenance_task = asyncio.create_task(self._maintenance_loop())

    @asynccontextmanager
    async def _group_operation(self, event, session_id):
        group = self._group_identity(event) if event is not None else ""
        if event is not None:
            self._require_session_access(event, session_id)
        if group:
            self._active_groups[group] += 1
        try:
            yield
        finally:
            if group:
                self._active_groups[group] -= 1
                if not self._active_groups[group]:
                    del self._active_groups[group]

    @asynccontextmanager
    async def _session_operation(self, session_id, event=None):
        if self._stopping:
            raise SandboxBusyError("Plugin is shutting down.")
        self._start_maintenance()
        lock = self._get_session_lock(session_id)
        if lock.locked() or self._has_pending_cleanup(session_id):
            raise SandboxBusyError("Another sandbox operation is active in this session.")
        async with lock, self._group_operation(event, session_id):
            completion = asyncio.get_running_loop().create_future()
            self._operation_completions.add(completion)
            try:
                yield
            finally:
                if not completion.done():
                    completion.set_result(None)
                self._operation_completions.discard(completion)

    def _has_pending_cleanup(self, session_id):
        task = self._session_cleanup_tasks.get(session_id)
        return task is not None and not task.done()

    async def _configure_capacity(self):
        await self._capacity.configure(
            self._safe_int(config_get(self.config, "max_running_sandboxes"), DEFAULT_MAX_RUNNING_SANDBOXES, minimum=1, maximum=20),
            self._safe_int(config_get(self.config, "max_queue_size"), DEFAULT_MAX_QUEUE_SIZE, minimum=0, maximum=100),
            self._safe_int(config_get(self.config, "queue_wait_timeout"), DEFAULT_QUEUE_WAIT_TIMEOUT, minimum=1, maximum=120),
        )

    async def _maintenance_loop(self):
        while True:
            try:
                await self._maintain_sessions()
            except Exception:
                logger.warning(f"[E2B] Maintenance failed: {self._key_pool.redact(traceback.format_exc())}")
            await asyncio.sleep(5)

    async def _maintain_sessions(self):
        idle_seconds = self._safe_int(
            config_get(self.config, "idle_pause_seconds"), DEFAULT_IDLE_PAUSE_SECONDS,
            minimum=5, maximum=3600,
        )
        now = time.time()
        if time.monotonic() - self._last_usage_cleanup >= 60:
            self._last_usage_cleanup = time.monotonic()
            try:
                self._usage.prune(now)
            except Exception:
                logger.warning("[E2B] Could not prune usage data.")
        sessions = list(self.sandbox_sessions.items())
        try:
            limited = self._usage.runtime_limits_reached(
                ((session, *self._session_usage_subjects(session, meta)) for session, meta in sessions
                 if meta.get("status") == "running"), now,
            )
        except Exception:
            limited = set()
            logger.warning("[E2B] Could not check running sandbox limits.")
        for session_id, meta in sessions:
            if meta.get("status") == "paused":
                continue
            lock = self._get_session_lock(session_id)
            if lock.locked() or self._has_pending_cleanup(session_id):
                continue
            if (meta.get("status") == "running" and session_id not in limited
                    and now - meta.get("last_active", now) < idle_seconds):
                continue
            async with lock:
                if self.sandbox_sessions.get(session_id) is meta:
                    if self._session_pause_mode(meta) == PauseMode.NONE:
                        try:
                            await self._kill_sandbox_by_id(session_id)
                        except Exception as exc:
                            logger.warning(
                                f"[E2B] Idle cleanup failed for non-pausable {session_id}: {self._key_pool.redact(exc)}"
                            )
                    else:
                        await self._pause_session_safely(session_id)
        await self._cleanup_expired_sessions()

    def _sdk_options(self, session_id=None, key_id=None, account_id=None, provider_id=None):
        meta = self.sandbox_sessions.get(session_id, {}) if session_id else {}
        pid = provider_id or self._session_provider_id(meta)
        # 已有沙箱的管理动作必须使用原所属账户，严禁使用新沙箱轮询游标对应的 Key
        owner_key = key_id or meta.get("key_id") or ""
        owner_acc = account_id or meta.get("account_id") or ""
        pool = getattr(self, "_resource_pool", None)
        if pool is not None:
            resolved_key = owner_key
            # 对无记录 key_id 的旧 E2B 会话保持严格拒猜语义；仅非 E2B 默认迁移会话才不强制 owner_acc
            if owner_acc or resolved_key or pid in ("", "e2b"):
                api_key, options, resolved_acc, resolved_key = pool.resolve_owner(
                    provider_id=pid,
                    account_id=owner_acc,
                    key_id=resolved_key,
                )
            else:
                api_key = self._key_pool.resolve(None)
                options = {}
                resolved_acc = ""
        else:
            api_key = self._key_pool.resolve(owner_key or None)
            options = {}
            resolved_acc = owner_acc or LEGACY_E2B_ACCOUNT_ID
            resolved_key = owner_key
        return {
            "api_key": api_key,
            "proxy": str(config_get(self.config, "proxy", DEFAULT_PROXY) or "").strip() or None,
            "options": options,
            "account_id": resolved_acc,
            "key_id": resolved_key,
            "provider_id": pid,
        }

    def _is_sandbox_not_found(self, exc, provider_id=None):
        return self._get_provider(provider_id).is_not_found(exc)

    def _is_activation_rejected(self, exc, provider_id=None):
        return self._get_provider(provider_id).is_activation_rejected(exc)

    def _api_error_status(self, exc, provider_id=None):
        return self._get_provider(provider_id).api_error_status(exc)

    async def _pause_session_safely(self, session_id, sandbox=None):
        meta = self.sandbox_sessions.get(session_id)
        if not meta:
            return True
        if meta.get("status") == "paused":
            self._stop_runtime(session_id, meta.get("paused_at"))
            await self._capacity.release(session_id)
            return True
        provider = self._get_provider(self._session_provider_id(meta))
        if self._session_pause_mode(meta, provider=provider) == PauseMode.NONE:
            logger.warning(f"[E2B] Provider {provider.provider_id} does not support pause for {session_id}.")
            return False
        try:
            if not meta.get("sandbox_id"):
                await self._recover_uncertain_sandbox(session_id)
                meta = self.sandbox_sessions[session_id]
                provider = self._get_provider(self._session_provider_id(meta))
            if sandbox is None:
                opts = self._sdk_options(session_id=session_id)
                await invoke_provider_method(
                    provider.pause_by_id,
                    api_key=opts["api_key"],
                    sandbox_id=meta["sandbox_id"],
                    proxy=opts.get("proxy") or "",
                    options=opts.get("options") or {},
                )
            else:
                await asyncio.wait_for(self._pause_sandbox(sandbox, provider_id=provider.provider_id), SANDBOX_API_TIMEOUT)
            meta["status"] = "paused"
            meta["paused_at"] = time.time()
            self._stop_runtime(session_id, meta["paused_at"])
            self._save_sandbox_sessions()
            await self._capacity.release(session_id)
            limit = int(FREE_TIER_PRESETS.get(provider.provider_id, {}).get("saved_vm_limit") or 0)
            if limit > 0:
                await self._evict_saved_vms_if_needed(
                    provider.provider_id,
                    meta.get("account_id") or "",
                    max_saved=max(0, limit - 1),
                    exclude_session_id=session_id,
                )
            return True
        except Exception as exc:
            if self._is_sandbox_not_found(exc, provider_id=provider.provider_id):
                self._delete_sandbox_session(session_id)
                await self._capacity.release(session_id)
                return True
            meta["status"] = "unknown"
            self._save_sandbox_sessions()
            logger.warning(f"[E2B] Pause not confirmed for {session_id}; slot retained: {self._key_pool.redact(exc)}")
            return False

    async def _finish_pause(self, session_id, sandbox=None):
        if self._has_pending_cleanup(session_id):
            return await asyncio.shield(self._session_cleanup_tasks[session_id])
        task = asyncio.create_task(self._pause_session_safely(session_id, sandbox))
        self._session_cleanup_tasks[session_id] = task
        self._cleanup_tasks.add(task)

        def finished(completed):
            self._cleanup_tasks.discard(completed)
            if self._session_cleanup_tasks.get(session_id) is completed:
                self._session_cleanup_tasks.pop(session_id, None)

        task.add_done_callback(finished)
        return await asyncio.shield(task)

    async def _recover_uncertain_sandbox(self, session_id):
        """通过创建前持久化的 request_id 元数据找回响应丢失的沙箱，绝不盲目重复创建。"""
        meta = self.sandbox_sessions[session_id]
        request_id = meta.get("request_id")
        provider = self._get_provider(self._session_provider_id(meta))
        if not request_id or not provider.is_available() or not provider.capabilities.inventory_list:
            raise RuntimeError("Sandbox activation is unconfirmed; its slot is retained for cleanup.")
        matches, complete = await asyncio.wait_for(
            self._cloud_inventory(
                meta.get("key_id"),
                {"request_id": request_id},
                provider_id=provider.provider_id,
                account_id=meta.get("account_id") or "",
            ),
            SANDBOX_API_TIMEOUT,
        )
        if not complete or len(matches) != 1:
            raise RuntimeError("Sandbox activation is unconfirmed; retry cleanup later.")
        meta["sandbox_id"] = str(matches[0].sandbox_id)
        self._save_sandbox_sessions()

    async def _cloud_inventory(self, key_id, tags, provider_id=None, account_id="", options=None):
        provider = self._get_provider(provider_id)
        opts = self._sdk_options(key_id=key_id, account_id=account_id, provider_id=provider.provider_id)
        return await invoke_provider_method(
            provider.list_instances,
            api_key=opts["api_key"],
            proxy=opts.get("proxy") or "",
            metadata=tags,
            options=options if options is not None else (opts.get("options") or {}),
        )

    async def _evict_saved_vms_if_needed(
        self,
        provider_id: str,
        account_id: str,
        *,
        max_saved: int,
        exclude_session_id: str = "",
    ):
        """对存在 Saved VM 上限的供应商（如 Freestyle 10 台）按 LRU 自动淘汰最早休眠实例。"""
        if max_saved < 0:
            return
        candidates = []
        for sid, meta in list(self.sandbox_sessions.items()):
            if sid == exclude_session_id or not isinstance(meta, dict):
                continue
            if self._session_provider_id(meta) != provider_id:
                continue
            if str(meta.get("account_id") or "") != str(account_id or ""):
                continue
            if meta.get("status") == "paused":
                ts = float(meta.get("paused_at") or meta.get("last_active") or meta.get("created_at") or 0.0)
                candidates.append((ts, sid))
        if len(candidates) <= max_saved:
            return
        candidates.sort(key=lambda item: item[0])
        to_evict = len(candidates) - max_saved
        for _, sid in candidates[:to_evict]:
            lock = self._get_session_lock(sid)
            if lock.locked() or self._has_pending_cleanup(sid):
                continue
            async with lock:
                try:
                    await self._kill_sandbox_by_id(sid)
                    logger.info(f"[E2B] Saved VM 数量超限，已按 LRU 清理休眠会话 {sid} ({provider_id})")
                except Exception as exc:
                    logger.warning(f"[E2B] LRU 淘汰休眠会话 {sid} 失败: {self._key_pool.redact(exc)}")

    async def _kill_sandbox_by_id(self, session_id):
        meta = self.sandbox_sessions.get(session_id)
        if not meta:
            await self._capacity.release(session_id)
            return
        if not meta.get("sandbox_id"):
            await self._recover_uncertain_sandbox(session_id)
            meta = self.sandbox_sessions.get(session_id)
        provider = self._get_provider(self._session_provider_id(meta))
        try:
            opts = self._sdk_options(session_id=session_id)
            await invoke_provider_method(
                provider.kill_by_id,
                api_key=opts["api_key"],
                sandbox_id=meta["sandbox_id"],
                proxy=opts.get("proxy") or "",
                options=opts.get("options") or {},
            )
        except Exception as exc:
            if not self._is_sandbox_not_found(exc, provider_id=provider.provider_id):
                # 云端销毁未确认成功时保留本地唯一记录句柄，供后续重试
                raise
        self._delete_sandbox_session(session_id)
        await self._capacity.release(session_id)

    async def _refresh_session_state(self, session_id):
        meta = self.sandbox_sessions.get(session_id)
        if not meta:
            return
        if not meta.get("sandbox_id"):
            await self._recover_uncertain_sandbox(session_id)
            meta = self.sandbox_sessions.get(session_id)
        provider = self._get_provider(self._session_provider_id(meta))
        opts = self._sdk_options(session_id=session_id)
        info = await invoke_provider_method(
            provider.get_info,
            api_key=opts["api_key"],
            sandbox_id=meta["sandbox_id"],
            proxy=opts.get("proxy") or "",
            timeout=SANDBOX_API_TIMEOUT,
            options=opts.get("options") or {},
        )
        if info is None:
            self._delete_sandbox_session(session_id)
            await self._capacity.release(session_id)
            return
        await self._apply_cloud_state(session_id, info)

    async def _apply_cloud_state(self, session_id, info, *, require_persist=False):
        meta = self.sandbox_sessions[session_id]
        previous = dict(meta) if require_persist else None
        if not meta.get("sandbox_id"):
            meta["sandbox_id"] = str(info.sandbox_id)
        state = getattr(info.state, "value", info.state)
        meta["status"] = state if state in ("running", "paused") else "unknown"
        if state == "paused":
            meta.setdefault("paused_at", time.time())
        else:
            meta.pop("paused_at", None)
        if self._save_sandbox_sessions() is False and require_persist:
            meta.clear()
            meta.update(previous)
            raise RuntimeError("Cannot persist reconciled sandbox state.")

        if state == "paused":
            self._stop_runtime(session_id, meta["paused_at"])
            await self._capacity.release(session_id)
            return
        # 未识别的云端状态继续保留运行名额。
        self._capacity.occupied.add(session_id)
        end_at = getattr(info, "end_at", None)
        if state == "running" and isinstance(end_at, datetime) and end_at.tzinfo is not None:
            try:
                self._usage.observe_running(session_id, end_at.timestamp(), time.time(),
                                            *self._session_usage_subjects(session_id, meta))
            except Exception:
                logger.warning("[E2B] Could not update the runtime estimate from cloud state.")

    async def _cleanup_expired_sessions(self):
        if self._last_expired_cleanup is not None and time.monotonic() - self._last_expired_cleanup < 60:
            return
        self._last_expired_cleanup = time.monotonic()
        now = time.time()
        cutoff = now - DEFAULT_SESSION_RETENTION_HOURS * 3600
        paused_cutoff = now - self._safe_int(
            config_get(self.config, "paused_sandbox_retention_hours"), DEFAULT_PAUSED_RETENTION_HOURS,
            minimum=1, maximum=720,
        ) * 3600
        expired_session_ids = {
            session_id for session_id in self.session_last_access.keys() | self.sandbox_sessions.keys()
            if (
                session_id not in self.sandbox_sessions
                and self.session_last_access.get(session_id, 0) < cutoff
            ) or (
                self.sandbox_sessions.get(session_id, {}).get("status") == "paused"
                and self.sandbox_sessions[session_id].get(
                    "paused_at", self.sandbox_sessions[session_id].get("last_active", 0)
                ) < paused_cutoff
            )
        }

        if not expired_session_ids:
            return

        for session_id in expired_session_ids:
            lock = self._get_session_lock(session_id)
            if lock.locked() or self._has_pending_cleanup(session_id):
                continue
            async with lock:
                try:
                    await self._kill_sandbox_by_id(session_id)
                except Exception as exc:
                    logger.warning(f"[E2B] Expired sandbox cleanup unconfirmed for {session_id}: {self._key_pool.redact(exc)}")
                    continue
                self._evict_session_memory_cache(session_id)
                logger.info(f"[E2B] Cleaned expired session cache: {session_id}")
            self.session_locks.pop(session_id, None)

    async def _get_or_create_session_sandbox(
        self,
        event: AstrMessageEvent,
        template: str = "",
        timeout: int = DEFAULT_SANDBOX_TIMEOUT,
        create_if_missing: bool = True,
        session_id: str = "",
        charge_call: bool = False,
    ):
        session_id = session_id or self._get_session_id(event)
        sandbox_meta = self.sandbox_sessions.get(session_id, {})
        requested_template = self._effective_template(template)
        existing_template = str(sandbox_meta.get("template") or "")
        admitted = not charge_call
        subjects = self._usage_subjects(event)
        group = self._group_identity(event)
        pool = getattr(self, "_resource_pool", None)
        router = getattr(self, "_router", None)
        if sandbox_meta:
            provider_id = self._session_provider_id(sandbox_meta)
            provider = self._get_provider(provider_id)
            if pool is not None and pool.provider_state(provider_id) == "disabled":
                raise RuntimeError(f"{provider.display_name} 已被管理员停用，请先清理或迁移会话。")
            bound_acc_id = str(sandbox_meta.get("account_id") or "")
            if pool is not None and bound_acc_id:
                bound_acc = pool.get_internal_account(bound_acc_id)
                if bound_acc and bound_acc.get("state") == "disabled":
                    raise RuntimeError(f"绑定账号 {bound_acc.get('alias') or bound_acc_id} 已被停用，请先清理或迁移会话。")
            if not provider.is_available():
                if provider_id == "e2b":
                    raise RuntimeError("E2B API Key or AsyncSandbox SDK is missing.")
                raise RuntimeError(f"{provider.display_name} API Key or SDK is missing.")
        await self._configure_capacity()
        if sandbox_meta and not sandbox_meta.get("sandbox_id"):
            await self._recover_uncertain_sandbox(session_id)

        if sandbox_meta.get("sandbox_id"):
            if requested_template and existing_template and requested_template != existing_template:
                raise RuntimeError(
                    "This session already has a sandbox with a different template. "
                    "Kill the current sandbox before switching templates."
                )

            # 在占用运行名额或修改暂停记录前先完成本地账户配置与 SDK 能力校验
            opts = self._sdk_options(session_id=session_id)
            owner = opts["key_id"] or sandbox_meta.get("key_id") or self._key_pool.legacy_id
            owner_account = sandbox_meta.get("account_id") or (
                opts["account_id"] if opts["account_id"] and opts["account_id"] != LEGACY_E2B_ACCOUNT_ID else ""
            )
            provider_id = opts["provider_id"]
            provider = self._get_provider(provider_id)
            caps = (
                provider.capabilities_for(opts.get("options"))
                if hasattr(provider, "capabilities_for")
                else provider.capabilities
            )
            if not caps.reconnect:
                if provider_id == "e2b":
                    raise RuntimeError("Current E2B SDK does not support reconnecting sandboxes.")
                raise RuntimeError(f"{provider.display_name} does not support reconnecting sandboxes.")
            await self._capacity.acquire(session_id)
            try:
                granted = self._reserve_runtime(session_id, subjects, timeout, check_admit=not admitted)
                extra_session_meta = (
                    {
                        "work_dir": provider.work_dir,
                        "upload_dir": provider.upload_dir,
                        "pause_mode": caps.pause_mode.value,
                    }
                    if provider_id != "e2b"
                    else {}
                )
                self._update_sandbox_session(
                    session_id, sandbox_meta["sandbox_id"], template=existing_template,
                    status="starting", key_id=owner, require_persist=True, group_id=group, usage_user=subjects[0],
                    provider_id=provider_id, account_id=owner_account, **extra_session_meta,
                )
                if not admitted:
                    # 本地写盘确认后、发起云端重连前正式记入调用次数与冷却，避免排队繁忙误扣配额
                    self._usage.commit_admit(*subjects)
                    admitted = True
            except Exception:
                self._pending_runtime.pop(session_id, None)
                if self.sandbox_sessions.get(session_id) is not sandbox_meta:
                    self.sandbox_sessions[session_id] = sandbox_meta
                    self._save_sandbox_sessions()
                if sandbox_meta.get("status") == "paused":
                    await self._capacity.release(session_id)
                raise
            sandbox = None
            shortened = False
            try:
                started = time.time()
                sandbox = await self._connect_to_existing_sandbox(
                    sandbox_meta["sandbox_id"], timeout=granted,
                    key_id=owner, account_id=owner_account, provider_id=provider_id,
                )
                if self._usage.has_runtime_limits(*subjects):
                    # connect 只能延长云端已运行实例的超时，本地记录也可能尚未同步外部恢复。
                    handle = ensure_sandbox_handle(
                        sandbox,
                        provider_id=provider.provider_id,
                        work_dir=provider.work_dir,
                        upload_dir=provider.upload_dir,
                    )
                    if handle.capabilities.extend_timeout:
                        shortened = bool(
                            await asyncio.wait_for(handle.set_timeout(granted), timeout=SANDBOX_API_TIMEOUT)
                        )
            except BaseException as exc:
                if self._is_sandbox_not_found(exc, provider_id=provider_id):
                    self._delete_sandbox_session(session_id)
                    await self._capacity.release(session_id)
                elif sandbox is None and sandbox_meta.get("status") == "paused" and self._is_activation_rejected(exc, provider_id=provider_id):
                    # 云端明确拒绝重连并未唤醒已暂停虚拟机，恢复原有暂停记录并释放槽位
                    self.sandbox_sessions[session_id] = sandbox_meta
                    self._save_sandbox_sessions()
                    await self._capacity.release(session_id)
                    raise
                else:
                    self._begin_runtime(session_id, subjects, started, granted, reconnect=True)
                    self.sandbox_sessions[session_id]["status"] = "unknown"
                    self._save_sandbox_sessions()
                    await self._finish_pause(session_id)
                    raise
            else:
                self._update_sandbox_session(
                    session_id, sandbox_meta["sandbox_id"],
                    template=existing_template, status="running", provider_id=provider_id,
                    account_id=owner_account,
                )
                self._begin_runtime(session_id, subjects, started, granted, reconnect=not shortened)
                return (
                    sandbox, self.sandbox_sessions[session_id],
                    f"Connected to existing sandbox {sandbox_meta['sandbox_id']}.",
                )
            finally:
                self._pending_runtime.pop(session_id, None)

        if not create_if_missing:
            return None, {}, ""

        group_policy = self._group_provider_policy(event=event, group=group) if hasattr(self, "_group_provider_policy") else ""
        if router is None and pool is None:
            default_provider_id = self._default_provider_id() if hasattr(self, "_default_provider_id") else "e2b"
            if not self._key_pool.has_keys or not self._get_provider(default_provider_id).is_available():
                raise RuntimeError("E2B API Key or AsyncSandbox SDK is missing.")
            self._key_pool.ensure_any_available()
        elif not pool.has_any_configured_credentials():
            raise RuntimeError("E2B API Key is missing.")

        proxy = str(config_get(self.config, "proxy", DEFAULT_PROXY) or "").strip()
        await self._capacity.acquire(session_id)
        last_rejection = None
        try:
            # 排队获得运行槽位后再领取候选供应链，避免排队超时/取消白消耗轮换次序
            if router is not None:
                candidates = await router.select_candidates(
                    group_policy=group_policy,
                    sandbox_sessions=self.sandbox_sessions,
                )
            else:
                default_pid = self._default_provider_id() if hasattr(self, "_default_provider_id") else "e2b"
                raw_cands = await self._key_pool.candidates()
                candidates = [
                    {
                        "provider_id": default_pid,
                        "account_id": LEGACY_E2B_ACCOUNT_ID,
                        "key_id": kid,
                        "api_key": sec,
                        "options": {},
                    }
                    for kid, sec in raw_cands
                ]

            if not candidates and router is not None and pool is not None:
                # 兼容旧配置/测试仅设 default_provider（如 freestyle/ephemeral）但尚未配置该供应商独立账号时借用 _key_pool
                default_pid = self._default_provider_id() if hasattr(self, "_default_provider_id") else "e2b"
                has_dedicated = any(
                    a["provider_id"] == default_pid for a in pool.list_accounts(sandbox_sessions=self.sandbox_sessions)
                )
                default_prov = self._get_provider(default_pid)
                if (
                    default_pid != "e2b"
                    and not has_dedicated
                    and pool.provider_state(default_pid) == "enabled"
                    and default_prov.is_available()
                    and self._key_pool.has_keys
                ):
                    raw_cands = await self._key_pool.candidates()
                    candidates = [
                        {
                            "provider_id": default_pid,
                            "account_id": "",
                            "key_id": kid,
                            "api_key": sec,
                            "options": {},
                        }
                        for kid, sec in raw_cands
                    ]

            if not candidates:
                if not group_policy and self._key_pool.has_keys and (pool is None or pool.provider_state("e2b") == "enabled"):
                    self._key_pool.ensure_any_available()
                raise RuntimeError("当前没有可用的云沙箱供应商或账号（可能均已停用、冷却、耗尽或未开启付费回退）。")

            for cand in candidates:
                cand_pid = cand["provider_id"]
                cand_acc = cand["account_id"]
                stored_account = cand_acc if (cand_pid != "e2b" or cand_acc != LEGACY_E2B_ACCOUNT_ID) else ""
                key_id = cand["key_id"]
                api_key = cand["api_key"]
                cand_options = cand.get("options") or {}
                provider = self._get_provider(cand_pid)

                saved_limit = int(FREE_TIER_PRESETS.get(cand_pid, {}).get("saved_vm_limit") or 0)
                if saved_limit > 0:
                    await self._evict_saved_vms_if_needed(
                        cand_pid, stored_account, max_saved=max(0, saved_limit - 1), exclude_session_id=session_id
                    )

                request_id = uuid.uuid4().hex
                request_started = None
                granted = timeout

                cand_caps = (
                    provider.capabilities_for(cand_options)
                    if hasattr(provider, "capabilities_for")
                    else provider.capabilities
                )
                extra_session_meta = (
                    {
                        "work_dir": provider.work_dir,
                        "upload_dir": provider.upload_dir,
                        "pause_mode": cand_caps.pause_mode.value,
                    }
                    if cand_pid != "e2b"
                    else {}
                )

                def mark_starting():
                    nonlocal request_started, admitted, granted
                    if pool is not None and stored_account:
                        pool.ensure_credential_available(stored_account, key_id)
                    elif pool is not None and cand_acc == LEGACY_E2B_ACCOUNT_ID:
                        pool.ensure_credential_available(cand_acc, key_id)
                    else:
                        self._key_pool.ensure_available(key_id)
                    granted = self._reserve_runtime(session_id, subjects, timeout, check_admit=not admitted)
                    self._update_sandbox_session(
                        session_id, "", template=requested_template, status="starting",
                        request_id=request_id, key_id=key_id, require_persist=True,
                        group_id=group, usage_user=subjects[0], provider_id=cand_pid,
                        account_id=stored_account, **extra_session_meta,
                    )
                    if not admitted:
                        # 即将发起云端创建时才正式扣减调用配额并记录冷却，切 Key 重试不重复计费
                        self._usage.commit_admit(*subjects)
                        admitted = True
                    request_started = time.time()
                    return granted

                try:
                    sandbox = await self._create_sandbox(
                        api_key=api_key, timeout=timeout, proxy=proxy, template=requested_template,
                        metadata={"plugin": PLUGIN_NAME, "request_id": request_id,
                                  "installation": self._usage.installation_id},
                        on_start=mark_starting, provider_id=cand_pid,
                        account_id=cand_acc, options=cand_options,
                    )
                    sandbox_id = self._extract_sandbox_id(sandbox)
                    if not sandbox_id:
                        raise RuntimeError("Sandbox created, but the SDK did not expose a sandbox ID.")
                except KeyInCooldownError:
                    # 在创建锁内重检发现该 Key 已进入冷却，尚未写状态也未发请求，直接换下一把
                    if request_started is not None:
                        self._delete_sandbox_session(session_id)
                    continue
                except BaseException as exc:
                    status = self._api_error_status(exc, provider_id=cand_pid)
                    account_rejected = (
                        isinstance(exc, Exception)
                        and (
                            self._key_pool.is_definitive_account_rejection(exc, status)
                            or provider.is_account_rejection(exc)
                        )
                    )
                    if not request_started or account_rejected or self._is_activation_rejected(exc, provider_id=cand_pid):
                        # 明确被拒绝的创建尝试必须在切换下一把 Key 等待前先删除本地意图记录
                        self._delete_sandbox_session(session_id)
                        if request_started and account_rejected:
                            last_rejection = exc
                            continue
                    else:
                        # 请求已发出但响应丢失（如超时/5xx）可能已在云端建出实例，保留归属等待找回，绝不跨账号重开
                        self._begin_runtime(session_id, subjects, request_started, granted)
                        self.sandbox_sessions[session_id]["status"] = "unknown"
                        self._save_sandbox_sessions()
                        await self._finish_pause(session_id)
                    raise

                else:
                    self._update_sandbox_session(
                        session_id, sandbox_id, template=requested_template,
                        status="running", key_id=key_id, provider_id=cand_pid,
                        account_id=stored_account, **extra_session_meta,
                    )
                    self._begin_runtime(session_id, subjects, request_started, granted)
                    return (
                        sandbox, self.sandbox_sessions[session_id],
                        f"Created sandbox {sandbox_id} for this session.",
                    )
                finally:
                    self._pending_runtime.pop(session_id, None)

            if last_rejection is None:
                if not group_policy and self._key_pool.has_keys:
                    self._key_pool.ensure_any_available()
                raise RuntimeError("All candidate E2B API Keys entered cooldown while waiting.")
            raise RuntimeError(
                "All configured E2B API Keys rejected sandbox creation or entered cooldown. "
                f"Last error: {self._key_pool.redact(last_rejection)}"
            )
        finally:
            # 若最终未保留任何沙箱记录（取消、明确拒绝或全部冷却），立即归还预留容量
            if session_id not in self.sandbox_sessions:
                await self._capacity.release(session_id)

    def _reserve_runtime(self, session_id, subjects, timeout, *, check_admit):
        if check_admit:
            denied = self._usage.check_admit(*subjects)
            if denied:
                raise UsageLimitReached(denied)
        granted, denied = self._usage.runtime_allowance(session_id, *subjects, timeout, self._pending_runtime.values())
        if denied:
            raise UsageLimitReached(denied)
        self._pending_runtime[session_id] = (*subjects, granted)
        return granted

    def _begin_runtime(self, session_id, subjects, start, timeout, *, reconnect=False):
        try:
            self._usage.begin_runtime(session_id, *subjects, time.time() + timeout, now=start,
                                      keep_longer_deadline=reconnect)
            self._pending_runtime.pop(session_id, None)
            meta = self.sandbox_sessions.get(session_id, {})
            acc_id = str(meta.get("account_id") or "")
            pid = self._session_provider_id(meta)
            if not acc_id and pid == "e2b":
                acc_id = LEGACY_E2B_ACCOUNT_ID
            active_runs = getattr(self, "_active_account_runs", None)
            if isinstance(active_runs, dict) and acc_id:
                if session_id not in active_runs or not reconnect:
                    active_runs[session_id] = (acc_id, pid, float(start))
        except Exception:
            logger.warning("[E2B] Could not record runtime start.")

    def _stop_runtime(self, session_id, now=None):
        try:
            stop_ts = time.time() if now is None else float(now)
            self._usage.stop_runtime(session_id, stop_ts)
            active_runs = getattr(self, "_active_account_runs", None)
            pool = getattr(self, "_resource_pool", None)
            if isinstance(active_runs, dict) and session_id in active_runs:
                acc_id, pid, start_ts = active_runs.pop(session_id)
                if pool is not None and stop_ts > start_ts:
                    pool.record_runtime_usage(acc_id, pid, stop_ts - start_ts)
        except Exception:
            logger.warning("[E2B] Could not record runtime end.")

    async def _connect_to_existing_sandbox(
        self,
        sandbox_id: str,
        timeout: int = DEFAULT_SANDBOX_TIMEOUT,
        key_id: str = None,
        account_id: str = "",
        provider_id: str = None,
    ):
        provider = self._get_provider(provider_id)
        if not provider.is_available():
            raise RuntimeError("self._sandbox_sdk class not found.")
        opts = self._sdk_options(
            key_id=key_id,
            account_id=account_id,
            provider_id=provider.provider_id,
        )
        return await invoke_provider_method(
            provider.connect,
            api_key=opts["api_key"],
            sandbox_id=sandbox_id,
            timeout=timeout,
            proxy=opts.get("proxy") or "",
            options=opts.get("options") or {},
        )

    async def _call_sandbox_entrypoint(
        self, method, kwargs, call_timeout: int, action_name: str,
        on_start=None, check_available=None,
    ):
        provider = self._get_provider("e2b")
        if check_available is None and on_start and action_name in ("create", "beta_create") and kwargs.get("api_key"):
            key_id = self._key_pool.identifier(kwargs["api_key"])
            check_available = lambda: self._key_pool.ensure_available(key_id)
        return await provider.call_entrypoint(
            method, kwargs, call_timeout, action_name,
            on_start=on_start, check_available=check_available,
        )

    async def _pause_sandbox(self, sandbox, provider_id=None):
        provider = self._get_provider(provider_id)
        handle = ensure_sandbox_handle(
            sandbox,
            provider_id=provider.provider_id,
            work_dir=provider.work_dir,
            upload_dir=provider.upload_dir,
        )
        return await handle.pause()

    async def _create_sandbox(
        self, api_key: str, timeout: int, proxy: str, template: str = "",
        metadata=None, on_start=None, provider_id: str = None,
        account_id: str = "", options: dict | None = None,
    ):
        provider = self._get_provider(provider_id)
        if not provider.is_available():
            raise RuntimeError("self._sandbox_sdk class not found.")

        opts = options or {}
        if template:
            effective_template = str(template).strip()
        elif opts.get("template"):
            effective_template = str(opts.get("template")).strip()
        elif provider.provider_id == "e2b":
            effective_template = str(config_get(self.config, "default_template", DEFAULT_TEMPLATE) or "").strip()
        else:
            effective_template = ""
        template = effective_template

        # 双层锁并发模型（严格固定加锁顺序：先按 Key 锁 -> 后全局速率准入锁）：
        # 1. 同一把 Key 的并发新建串行等待，首个 401/402/429 发布冷却后，同 Key 等待者零 RPC 跳过；
        # 2. 全局 _creation_lock 仅用于预约供应商发车间隔，不包裹耗时的海外网络 RPC，使多把不同 Key 真正并行创建。
        pool = getattr(self, "_resource_pool", None)
        key_id = pool.fingerprint(api_key) if pool is not None else self._key_pool.identifier(api_key)
        eff_account = account_id or LEGACY_E2B_ACCOUNT_ID
        min_interval = max(0.0, float(getattr(provider, "min_create_interval_seconds", 0.0) or 0.0))
        check_fn = (
            (lambda: pool.ensure_credential_available(eff_account, key_id))
            if (pool is not None and (account_id or provider.provider_id == "e2b"))
            else (lambda: self._key_pool.ensure_available(key_id))
        )
        lock_obj = pool.creation_lock(key_id) if pool is not None else self._key_pool.creation_lock(key_id)
        async with lock_obj:
            check_fn()
            async with self._creation_lock:
                check_fn()
                if min_interval > 0:
                    delay = self._next_creation_time - time.monotonic()
                    if delay > 0:
                        await asyncio.sleep(delay)
                    check_fn()
                    self._next_creation_time = time.monotonic() + min_interval
            try:
                return await invoke_provider_method(
                    provider.create,
                    api_key=api_key,
                    timeout=timeout,
                    proxy=proxy,
                    template=template,
                    metadata=metadata,
                    on_start=on_start,
                    check_available=check_fn,
                    options=options or {},
                )
            except Exception as exc:
                status = self._api_error_status(exc, provider_id=provider.provider_id)
                if self._key_pool.is_definitive_account_rejection(exc, status) or provider.is_account_rejection(exc):
                    # 在释放该 Key 创建锁前发布冷却，确保同 Key 排队请求立即感知
                    if pool is not None:
                        pool.reject(eff_account, key_id, status if status is not None else 429)
                    else:
                        self._key_pool.reject(key_id, status if status is not None else 429)
                raise
