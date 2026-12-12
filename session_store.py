"""沙箱会话持久化存储、用户准入白名单、群聊隔离作用域与内存缓存清理。"""

import asyncio
import json
import math
import os
import re
import time
from pathlib import Path

from astrbot.api import logger
from astrbot.api.event import AstrMessageEvent

from .constants import (
    DEFAULT_DUPLICATE_EXEC_WINDOW_SECONDS,
    DEFAULT_SANDBOX_SCOPE,
    DEFAULT_SESSION_RETENTION_HOURS,
    DEFAULT_TEMPLATE,
    PLUGIN_NAME,
)
from .utils import config_get


class SessionStoreMixin:
    def _get_plugin_data_dir(self):
        if self._host_data_path is not None:
            return Path(self._host_data_path()) / "plugin_data" / getattr(self, "name", PLUGIN_NAME)
        return Path(__file__).resolve().parent / "data"

    def _load_sandbox_sessions(self):
        self._plugin_data_dir.mkdir(parents=True, exist_ok=True)
        if not self._sandbox_state_path.exists():
            self.sandbox_sessions = {}
            return

        try:
            with open(self._sandbox_state_path, "r", encoding="utf-8") as file_obj:
                loaded = json.load(file_obj)
            # 丢失状态记录等同于丢失账户归属与运行槽位占用；损坏的状态文件绝不能静默当作空安装覆盖。
            if not isinstance(loaded, dict):
                raise ValueError("Session state must be an object.")
            for session_id, meta in loaded.items():
                if not isinstance(session_id, str) or not isinstance(meta, dict):
                    raise ValueError("Invalid session record.")
                for name in (
                    "sandbox_id", "key_id", "request_id", "template", "status",
                    "group_id", "usage_user", "provider_id", "account_id",
                    "work_dir", "upload_dir", "pause_mode",
                ):
                    if name in meta and not isinstance(meta[name], str):
                        raise ValueError("Invalid session identity or status.")
                if not (meta.get("sandbox_id") or meta.get("request_id")):
                    raise ValueError("Session has no recoverable identity.")
                for name in ("last_active", "paused_at", "idle_at", "created_at"):
                    value = meta.get(name)
                    if name in meta and (isinstance(value, bool)
                            or not isinstance(value, (int, float))
                            or not math.isfinite(value) or value < 0):
                        raise ValueError("Invalid session timestamp.")
            self.sandbox_sessions = loaded
            # 1.4 之前的旧状态文件没有记录账户指纹，使用旧版单 e2b_api_key 自动补写归属并持久化
            if self._key_pool.legacy_id:
                changed = False
                for meta in self.sandbox_sessions.values():
                    if (self._session_provider_id(meta) == "e2b" and not meta.get("account_id")
                            and not meta.get("key_id")):
                        meta["key_id"] = self._key_pool.legacy_id
                        changed = True
                if changed:
                    if self._save_sandbox_sessions() is False:
                        raise OSError("Session owner migration could not be saved.")
        except Exception as exc:
            logger.error(f"[E2B] Session state could not be loaded: {type(exc).__name__}")
            raise RuntimeError(
                "E2B session state could not be loaded safely. Preserve and repair "
                "sandbox_sessions.json (or restore a backup), then reload the plugin."
            ) from None

    def _save_sandbox_sessions(self):
        temp_path = self._sandbox_state_path.with_suffix(".tmp")
        try:
            self._plugin_data_dir.mkdir(parents=True, exist_ok=True)
            with open(temp_path, "w", encoding="utf-8") as file_obj:
                json.dump(self.sandbox_sessions, file_obj, ensure_ascii=False, indent=2, allow_nan=False)
                file_obj.flush()
                os.fsync(file_obj.fileno())
            temp_path.replace(self._sandbox_state_path)
            return True
        except Exception as exc:
            logger.warning(f"[E2B] Failed to save sandbox session state: {self._key_pool.redact(exc)}")
            return False

    def _get_session_lock(self, session_id: str):
        lock = self.session_locks.get(session_id)
        if lock is None:
            lock = asyncio.Lock()
            self.session_locks[session_id] = lock
        return lock

    def _normalize_user_whitelist(self):
        raw_value = config_get(self.config, "user_whitelist", [])
        if isinstance(raw_value, str):
            entries = re.split(r"[\r\n,]+", raw_value)
        elif isinstance(raw_value, list):
            entries = raw_value
        else:
            entries = []
        return {str(item).strip() for item in entries if str(item).strip()}

    def _get_user_id(self, event: AstrMessageEvent):
        message_obj = getattr(event, "message_obj", None)
        sender = getattr(message_obj, "sender", None) if message_obj is not None else None
        return (
            getattr(sender, "user_id", None)
            or getattr(sender, "qq", None)
            or getattr(event, "sender_id", None)
            or event.get_sender_id()
        )

    def _is_user_allowed(self, event: AstrMessageEvent):
        scope, admission, _ = self._group_rule(event)
        if scope == "disabled":
            return False
        if admission == "all":
            return True
        if config_get(self.config, "enable_user_whitelist", True) is False:
            return True
        whitelist = self._normalize_user_whitelist()
        if not whitelist:
            return False
        return str(self._get_user_id(event)).strip() in whitelist

    def _get_user_access_denied_message(self, event: AstrMessageEvent):
        if self._is_user_allowed(event):
            return ""
        if self._group_rule(event)[0] == "disabled":
            return "本群已停用云沙箱。"
        return (
            "Access denied: the current user is not in user_whitelist. "
            f"User ID: {self._get_user_id(event)}"
        )

    def _is_duplicate_execution(self, session_id: str, current_hash: str):
        if self.code_hashes.get(session_id) != current_hash:
            return False
        last_time = self.code_hash_timestamps.get(session_id, 0)
        return (time.time() - last_time) < DEFAULT_DUPLICATE_EXEC_WINDOW_SECONDS

    def _effective_template(self, template: str, provider_id: str, options: dict):
        explicit = str(template or "").strip()
        account_default = str(options.get("template") or "").strip()
        if explicit or account_default:
            return explicit or account_default
        if provider_id == "e2b":
            return str(config_get(self.config, "default_template", DEFAULT_TEMPLATE) or "").strip()
        return ""

    def _session_provider_id(self, meta=None) -> str:
        """读取会话所属供应商 ID；历史旧记录缺省兼容回退为 e2b。"""
        if isinstance(meta, dict):
            value = str(meta.get("provider_id") or "").strip()
            if value:
                return value
        return "e2b"

    def _extract_sandbox_id(self, sandbox):
        for attr in ("sandbox_id", "id"):
            value = getattr(sandbox, attr, None)
            if value:
                return str(value)
        metadata = getattr(sandbox, "metadata", None)
        for attr in ("sandbox_id", "id"):
            value = getattr(metadata, attr, None)
            if value:
                return str(value)
        return ""

    def _update_sandbox_session(
        self,
        session_id: str,
        sandbox_id: str,
        template: str = "",
        status: str = "running",
        request_id: str = "",
        key_id: str = "",
        require_persist: bool = False,
        group_id: str = "",
        usage_user: str = "",
        provider_id: str = "",
        account_id: str = "",
        work_dir: str = "",
        upload_dir: str = "",
        pause_mode: str = "",
    ):
        previous = self.sandbox_sessions.get(session_id, {})
        owner = key_id or previous.get("key_id", "")
        if not owner and (provider_id or self._session_provider_id(previous)) == "e2b":
            if not (account_id or previous.get("account_id")):
                owner = self._key_pool.legacy_id
        self.sandbox_sessions[session_id] = {
            "sandbox_id": str(sandbox_id),
            "template": str(template or ""),
            "status": status,
            "last_active": time.time(),
            "request_id": request_id or previous.get("request_id", ""),
            "key_id": owner,
            # 旧版记录未保存创建时间；恢复重连不是新建，保持为 0（未知）而不伪造最近时间
            "created_at": previous.get("created_at", 0) if previous else time.time(),
        }
        for name, value in (
            ("group_id", group_id),
            ("usage_user", usage_user),
            ("provider_id", provider_id),
            ("account_id", account_id),
            ("work_dir", work_dir),
            ("upload_dir", upload_dir),
            ("pause_mode", pause_mode),
        ):
            if value or previous.get(name):
                self.sandbox_sessions[session_id][name] = value or previous[name]
        if self._save_sandbox_sessions() is False and require_persist:
            # 此时尚未向云端发出激活请求，回滚内存记录并保持磁盘原文件不变
            if previous:
                self.sandbox_sessions[session_id] = previous
            else:
                self.sandbox_sessions.pop(session_id, None)
            raise RuntimeError("Cannot persist sandbox activation intent; activation was not sent.")

    def _delete_sandbox_session(self, session_id: str, *, require_persist=False):
        removed = self.sandbox_sessions.pop(session_id, None)
        if self._save_sandbox_sessions() is False and require_persist:
            if removed is not None:
                self.sandbox_sessions[session_id] = removed
            raise RuntimeError("Cannot persist sandbox record removal.")
        if removed:
            self._stop_runtime(session_id)
        if isinstance(removed, dict) and removed.get("sandbox_id"):
            removed_sandbox_id = removed["sandbox_id"]
            verified = getattr(self, "_verified_sandbox_packages", None)
            if isinstance(verified, dict):
                verified.pop(removed_sandbox_id, None)
            worker_pids = getattr(self, "_worker_pids", None)
            if isinstance(worker_pids, dict):
                worker_pids.pop(removed_sandbox_id, None)
            python_worker = getattr(self, "_python_worker", None)
            if python_worker is not None:
                python_worker.invalidate(removed_sandbox_id)
        # 销毁后的新虚拟机不再包含旧虚拟机的变量、已上传文件或执行副作用
        self.code_hashes.pop(session_id, None)
        self.code_hash_timestamps.pop(session_id, None)
        uploaded = getattr(self, "uploaded_session_files", None)
        if isinstance(uploaded, dict):
            uploaded.pop(session_id, None)

    def _evict_session_memory_cache(self, session_id: str):
        """统一释放单个已无活跃沙箱会话的内存缓存。"""
        self.session_last_access.pop(session_id, None)
        self.code_hashes.pop(session_id, None)
        self.code_hash_timestamps.pop(session_id, None)
        self.session_files.pop(session_id, None)
        self._file_event_ids.pop(session_id, None)
        self.generated_files.pop(session_id, None)
        self.sent_file_signatures.pop(session_id, None)
        uploaded = getattr(self, "uploaded_session_files", None)
        if isinstance(uploaded, dict):
            uploaded.pop(session_id, None)

    def _cleanup_session_cache(self):
        now = time.time()
        cutoff = now - DEFAULT_SESSION_RETENTION_HOURS * 3600
        expired_session_ids = [
            session_id
            for session_id, last_access in self.session_last_access.items()
            if last_access < cutoff and session_id not in self.sandbox_sessions
            and not (self.session_locks.get(session_id) and self.session_locks[session_id].locked())
            and not self._has_pending_cleanup(session_id)
        ]

        for session_id in expired_session_ids:
            self._evict_session_memory_cache(session_id)
            self.session_locks.pop(session_id, None)
            logger.info(f"[E2B] Cleaned expired session cache: {session_id}")

    def _mark_session_active(self, event: AstrMessageEvent):
        session_id = self._get_session_id(event)
        self.session_last_access[session_id] = time.time()
        if len(self.session_last_access) % 20 == 0:
            self._cleanup_session_cache()

    def _is_group_event(self, event: AstrMessageEvent, base_origin: str) -> bool:
        message_obj = getattr(event, "message_obj", None)
        if message_obj is not None and getattr(message_obj, "group_id", None):
            return True
        raw_message = getattr(message_obj, "raw_message", None) if message_obj is not None else None
        if isinstance(raw_message, dict) and raw_message.get("group_id"):
            return True
        return ":GroupMessage:" in str(base_origin or "")

    def _base_origin(self, event):
        return str(
            getattr(event, "unified_msg_origin", None)
            or getattr(event, "session_id", None)
            or event.get_sender_id()
        )

    def _default_scope(self):
        value = str(config_get(self.config, "sandbox_scope") or "").strip()
        return "group_member" if value == "group_member" else DEFAULT_SANDBOX_SCOPE

    def _group_identity(self, event):
        base = self._base_origin(event)
        if not self._is_group_event(event, base):
            return ""
        message = getattr(event, "message_obj", None)
        raw = getattr(message, "raw_message", None)
        get_group_id = getattr(event, "get_group_id", None)
        group = get_group_id() if callable(get_group_id) else None
        group = group or getattr(message, "group_id", None) or (raw.get("group_id") if isinstance(raw, dict) else "")
        platform, separator, _ = base.partition(":")
        if group and separator:
            return f"{platform}:GroupMessage:{group}"
        return base

    def _group_rule(self, event):
        return getattr(self, "_group_rules", {}).get(self._group_identity(event), ("inherit", "inherit", 0))

    def set_group_rule(self, group, scope, admission):
        previous, _, epoch = self._group_rules.get(group, ("inherit", "inherit", 0))
        default = self._default_scope()
        if previous == "inherit":
            epoch = max(epoch, self._default_scope_epoch)
        changed_scope = (default if previous == "inherit" else previous) != (default if scope == "inherit" else scope)
        epoch = self._usage.set_group(group, scope, admission, epoch, changed_scope)
        self._group_rules[group] = (scope, admission, epoch)

    def set_group_policy(self, group, provider_policy):
        policy = self._usage.set_group_policy(group, provider_policy)
        policies = getattr(self, "_group_policies", None)
        if not isinstance(policies, dict):
            policies = {}
            self._group_policies = policies
        if policy:
            policies[group] = policy
        else:
            policies.pop(group, None)
        return policy

    def _group_provider_policy(self, event=None, group: str = "") -> str:
        target_group = group or (self._group_identity(event) if event is not None else "")
        policies = getattr(self, "_group_policies", None) or {}
        policy = str(policies.get(target_group) or "").strip() if target_group else ""
        if policy and policy not in ("inherit", "auto"):
            return policy
        configured = str(config_get(self.config, "default_provider", "") or "").strip()
        if configured:
            registry = getattr(self, "_providers", None)
            if registry is None or registry.get(configured) is not None:
                return f"provider:{configured}"
        return ""

    def _effective_group_scope(self, group):
        """计算群聊当前生效的隔离策略与作用域代次。"""
        scope, _, epoch = getattr(self, "_group_rules", {}).get(group, ("inherit", "inherit", 0))
        if scope == "inherit":
            scope = self._default_scope()
            epoch = max(epoch, getattr(self, "_default_scope_epoch", 0))
        return scope, epoch

    def _session_group(self, session_id, meta):
        if meta.get("group_id"):
            return meta["group_id"]
        if ":GroupMessage:" not in session_id:
            return ""
        return session_id.split("#user:", 1)[0].split("#scope:", 1)[0]

    def _is_legacy_group_session(self, session_id: str) -> bool:
        """判断已有群聊沙箱记录是否属于切换隔离或停用前的旧作用域。"""
        if ":GroupMessage:" not in str(session_id or ""):
            return False
        has_user = "#user:" in session_id
        without_user = session_id.split("#user:", 1)[0]
        _, sep, scope_part = without_user.partition("#scope:")
        try:
            session_epoch = int(scope_part) if sep else 0
        except ValueError:
            session_epoch = -1
        group = self._session_group(session_id, self.sandbox_sessions.get(session_id, {}))
        eff_scope, eff_epoch = self._effective_group_scope(group)
        if eff_scope == "disabled":
            return True
        if session_epoch != eff_epoch:
            return True
        return (eff_scope == "group_member" and not has_user) or (eff_scope == "session" and has_user)

    def _get_session_id(self, event: AstrMessageEvent):
        base = self._group_identity(event)
        if not base:
            return self._base_origin(event)
        scope, epoch = self._effective_group_scope(base)
        if epoch:
            base = f"{base}#scope:{epoch}"
        if scope == "group_member":
            user_id = str(self._get_user_id(event) or "").strip()
            if user_id:
                return f"{base}#user:{user_id}"
        return base

    def _session_access_current(self, event, session_id):
        return self._is_user_allowed(event) and self._get_session_id(event) == session_id

    def _require_session_access(self, event, session_id):
        if not self._session_access_current(event, session_id):
            raise RuntimeError("群聊权限或隔离规则已变更，请重试。")

    def _usage_subjects(self, event):
        platform = self._base_origin(event).partition(":")[0]
        user = self._get_user_id(event)
        return (self._usage.ref("user", f"{platform}:{str(user).strip()}" if user else ""),
                self._usage.ref("group", self._group_identity(event)))

    def _session_usage_subjects(self, session_id, meta):
        return meta.get("usage_user", ""), self._usage.ref("group", self._session_group(session_id, meta))
