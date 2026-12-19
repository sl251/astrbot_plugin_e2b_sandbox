"""Authenticated AstrBot dashboard with local snapshots and explicit cloud actions."""

import asyncio
import hashlib
import hmac
import json
import math
import platform as py_platform
import re
import secrets
import time
from importlib import import_module
from importlib.metadata import PackageNotFoundError, version as package_version
from pathlib import Path

from .constants import (
    DEFAULT_IDLE_PAUSE_SECONDS,
    DEFAULT_MAX_QUEUE_SIZE,
    DEFAULT_MAX_RETURN_FILE_SIZE_MB,
    DEFAULT_MAX_RUNNING_SANDBOXES,
    DEFAULT_MAX_UPLOAD_FILE_SIZE_MB,
    DEFAULT_PAUSED_RETENTION_HOURS,
    DEFAULT_QUEUE_WAIT_TIMEOUT,
    DEFAULT_SANDBOX_SCOPE,
    INACTIVE_SESSION_STATES,
    MAX_RETURN_FILE_SIZE_MB,
    PLUGIN_NAME,
)
from .cloud_check import CloudCheck, CloudTargetChanged
from .providers import PauseMode
from .panel_config import StaleSettingsError, public_settings, save_settings
from .resource_pool import LEGACY_E2B_ACCOUNT_ID, ResourceInUseError
from .runtime_capacity import SandboxBusyError
from .usage_store import LIMITS, nonnegative
from .utils import config_get

SNAPSHOT_ROUTE = f"/{PLUGIN_NAME}/dashboard/snapshot"
ACTION_ROUTE = f"/{PLUGIN_NAME}/dashboard/action"
DASHBOARD_COOKIE = "astrbot_dashboard_jwt"
MAX_ACTION_BODY_BYTES = 4096
PUBLIC_HEADERS = {
    "Cache-Control": "no-store, private",
    "Pragma": "no-cache",
    "X-Content-Type-Options": "nosniff",
    "Referrer-Policy": "no-referrer",
}
_HEX_TOKEN = re.compile(r"^[0-9a-f]{64}$")
_SAFE_STATES = frozenset(("running", "paused", "idle", "starting", "unknown"))
_SAFE_SCOPES = frozenset(("session", "group_member"))
# 允许 AstrBot 自定义平台实例 ID（含中文等非空白、非冒号、非 # 字符），避免真实多平台配置被静默过滤
_PLATFORM_ID = re.compile(r"[^\s:\x00-\x1f\x7f#]{1,80}\Z")
_GROUP_ID = re.compile(r"[^\s:\x00-\x1f\x7f#]{1,80}:GroupMessage:[^\s\x00-\x1f\x7f#]{1,160}\Z")
_HISTORY_SESSION = re.compile(r"[0-9a-f]{24}\Z")
_READONLY_MANAGEMENT_ACTIONS = frozenset(("history", "diagnostics", "cloud_check", "simulate_routing"))
_MANAGEMENT_FIELDS = {
    "history": {"session", "key_ref", "result", "page"},
    "set_key": {"key_ref", "retired"},
    "set_group": {"group", "scope", "admission"},
    "cloud_check": set(),
    "cloud_repair": {"finding_ref", "confirm"},
    "diagnostics": set(),
    "set_provider_enabled": {"provider_id", "state"},
    "save_account": {"provider_id", "alias"},
    "delete_account": {"account_id"},
    "add_credential": {"account_id", "secret"},
    "update_credential": {"account_id", "cred_id"},
    "remove_credential": {"account_id", "cred_id"},
    "test_account": {"account_id"},
    "calibrate_quota": {"account_id", "remaining_usd"},
    "set_routing": {"strategy", "allow_paid_fallback"},
    "save_panel_settings": {"changes", "expected_revision"},
    "simulate_routing": set(),
    "set_extension": {"package", "entry_point", "approved"},
}
_OPTIONAL_MANAGEMENT_FIELDS = {
    "set_group": {"provider_policy"},
    "set_routing": {"paid_mode"},
    "save_account": {"account_id", "api_key", "key_alias", "options", "billing_mode", "lane", "priority", "state"},
    "add_credential": {"alias"},
    "update_credential": {"alias", "retired"},
    "test_account": {"cred_id"},
    "simulate_routing": {"group"},
}


class PanelError(Exception):
    """仅允许将预定义的常量级公开错误文案返回给前端浏览器。"""

    def __init__(self, code, message, status_code=409):
        super().__init__(message)
        self.code = code
        self.message = message
        self.status_code = status_code


def _number(value, default=0.0):
    if not isinstance(value, (int, float)) or isinstance(value, bool):
        return default
    return float(value) if math.isfinite(value) else default


def _bounded_int(value, default, minimum, maximum):
    if isinstance(value, bool):
        return default
    try:
        value = int(value)
    except (TypeError, ValueError, OverflowError):
        value = default
    return min(maximum, max(minimum, value))


class WebPanel:
    """每个插件实例独占一个适配器；close() 返回后不再遗留处理中的面板请求。"""

    def __init__(self, plugin):
        self.plugin = plugin
        self.available = False
        self.unavailable_reason = "当前宿主不支持安全的插件页面 Web API，面板未启用。"
        self._web = None
        self._jwt = None
        self._salt = secrets.token_bytes(32)
        self._started_at = time.time()
        self._closed = False
        self._plugin_version_cache = None
        self._tasks = {}
        self._readonly_tasks = set()
        self._cloud = CloudCheck(plugin)
        self._cloud_lock = asyncio.Lock()
        self._findings = {}
        self._findings_until = 0
        self._cloud_empty_keys = set()
        # 保存当前实例绑定的方法引用，确保卸载时不会误删重载后新实例或其他插件注册的路由
        self._routes = (
            (SNAPSHOT_ROUTE, self._snapshot_view, ["GET"], "多云沙箱管理：脱敏本地快照"),
            (ACTION_ROUTE, self._action_view, ["POST"], "多云沙箱管理操作"),
        )

    def register(self):
        """在旧版宿主上安全关闭（Fail Closed），绝不回退注册无鉴权的公开路由。"""
        context = getattr(self.plugin, "context", None)
        register = getattr(context, "register_web_api", None)
        if self._closed or not callable(register):
            return False
        if not isinstance(getattr(context, "registered_web_apis", None), list):
            return False
        try:
            web = import_module("astrbot.api.web")
            jwt = import_module("jwt")
        except (ImportError, AttributeError):
            return False
        if not callable(getattr(web, "json_response", None)):
            return False
        if "request" not in vars(web) or not callable(getattr(jwt, "decode", None)):
            return False
        self._web, self._jwt = web, jwt
        try:
            for route, handler, methods, description in self._routes:
                register(route, handler, list(methods), description)
        except Exception:
            self.unregister()
            return False
        self.available = True
        self.unavailable_reason = ""
        return True

    def unregister(self):
        apis = getattr(getattr(self.plugin, "context", None), "registered_web_apis", None)
        if isinstance(apis, list):
            handlers = {id(entry[1]) for entry in self._routes}
            apis[:] = [
                entry for entry in apis
                if not (isinstance(entry, (list, tuple)) and len(entry) >= 2
                        and id(entry[1]) in handlers)
            ]
        self.available = False

    async def close(self):
        """停止接受新请求、取消只读查询并等待已进入锁作用域的写操作完成。"""
        self._closed = True
        self.unregister()
        for task in tuple(self._readonly_tasks):
            task.cancel()
        if self._tasks:
            await asyncio.gather(*tuple(self._tasks.values()), return_exceptions=True)

    async def _run_action(self, key, operation, *, readonly=False):
        task = asyncio.create_task(operation)
        self._tasks[key] = task
        if readonly:
            self._readonly_tasks.add(task)

        def finished(completed):
            self._tasks.pop(key, None)
            self._readonly_tasks.discard(completed)
            if not completed.cancelled():
                completed.exception()

        task.add_done_callback(finished)
        return await asyncio.shield(task)

    def _authorize(self, request):
        # username 与 plugin_name 由宿主鉴权网关注入，绝不采信请求体、Query 或客户端自定义头
        denied = PanelError("unauthorized", "请先登录 AstrBot WebUI。", 401)
        try:
            username = request.username
            if not isinstance(username, str) or not username.strip():
                raise denied
            if request.plugin_name != PLUGIN_NAME:
                raise denied
            authorization = request.headers.get("Authorization", "")
            if authorization:
                if not authorization.startswith("Bearer "):
                    raise denied
                token = authorization[7:]
            else:
                token = request.cookies.get(DASHBOARD_COOKIE, "")
            if not isinstance(token, str) or not token or len(token) > 16384:
                raise denied
            raw_request = request
            get_current = getattr(request, "_get_current", None)
            if callable(get_current):
                raw_request = get_current()
            secret = getattr(raw_request, "_request").app.state.jwt_secret
            if not isinstance(secret, str) or not secret:
                raise denied
            payload = self._jwt.decode(
                token, secret, algorithms=["HS256"],
                options={"require": ["exp", "username"]},
            )
            if not isinstance(payload, dict) or payload.get("username") != username:
                raise denied
            # 拦截页面静态资源受限 Token 被冒充为管理台凭据
            if any(name in payload for name in
                   ("token_type", "purpose", "plugin_name", "page_name")):
                raise denied
            if any(request.query.get(name) for name in ("token", "api_key", "key")):
                raise denied
        except PanelError:
            raise
        except Exception:
            raise denied from None
        self._ensure_running()

    def _ensure_running(self):
        if self._closed or getattr(self.plugin, "_stopping", False):
            raise PanelError("stopping", "插件正在停止，请稍后刷新。", 503)

    def _reply(self, data=None, error=None):
        if error is not None:
            payload = {
                "status": "error", "message": error.message,
                "data": {"code": error.code},
            }
            status = error.status_code
        else:
            payload = {"status": "ok", "data": data}
            status = 200
        return self._web.json_response(payload, status_code=status, headers=PUBLIC_HEADERS)

    async def _snapshot_view(self):
        return await self.handle_snapshot(self._web.request)

    async def _action_view(self):
        return await self.handle_action(self._web.request)

    async def handle_snapshot(self, request):
        try:
            self._authorize(request)
            if request.method != "GET":
                raise PanelError("method_not_allowed", "此接口仅支持 GET。", 405)
            return self._reply(self.snapshot())
        except PanelError as exc:
            return self._reply(error=exc)
        except Exception:
            return self._reply(error=PanelError("snapshot_failed", "暂时无法读取本地快照。", 503))

    def _public_text(self, value, limit=240):
        if not isinstance(value, str):
            return ""
        prepared = getattr(self, "_snapshot_secrets", None)
        if prepared is None:
            resource_pool = getattr(self.plugin, "_resource_pool", None)
            values = resource_pool.all_secrets() if resource_pool else getattr(
                getattr(self.plugin, "_key_pool", None), "_keys", {}
            ).values()
            prepared = sorted({v for v in values if isinstance(v, str) and v}, key=len, reverse=True)
        for key in prepared:
            value = value.replace(key, "[已脱敏]")
        value = re.sub(r"[\x00-\x1f\x7f]", " ", value)
        return value if len(value) <= limit else value[:limit] + "…"

    def _reference(self, session_id):
        return hmac.new(self._salt, session_id.encode("utf-8"), hashlib.sha256).hexdigest()

    def _version(self, session_id, meta):
        # 同时绑定生命周期标识、所属供应商与状态时间戳，确保沙箱恢复、换绑或重建后旧快照令牌立即失效
        fields = [session_id]
        for name in ("provider_id", "sandbox_id", "key_id", "request_id", "status", "last_active", "paused_at", "idle_at"):
            value = meta.get(name)
            fields.append(value if isinstance(value, (str, int, float, type(None)))
                          and not isinstance(value, bool) else None)
        encoded = json.dumps(fields, ensure_ascii=False, separators=(",", ":"),
                             allow_nan=False).encode("utf-8")
        return hmac.new(self._salt, encoded, hashlib.sha256).hexdigest()

    def _owner_known(self, meta, *, accounts=None):
        owner = meta.get("key_id")
        account_id = meta.get("account_id") or ""
        if not (isinstance(owner, str) and bool(owner)) and not (isinstance(account_id, str) and bool(account_id)):
            return False
        provider_id = self.plugin._session_provider_id(meta) if hasattr(self.plugin, "_session_provider_id") else "e2b"
        resource_pool = getattr(self.plugin, "_resource_pool", None)
        if resource_pool is not None:
            try:
                resource_pool.resolve_owner(
                    provider_id=provider_id,
                    account_id=account_id if isinstance(account_id, str) else "",
                    key_id=owner if isinstance(owner, str) else "", accounts=accounts,
                )
                return True
            except Exception:
                return False
        pool = getattr(self.plugin, "_key_pool", None)
        return isinstance(owner, str) and bool(owner) and owner in getattr(pool, "_keys", {})

    def _key_ref(self, key_id):
        return self.plugin._usage.ref("key", key_id)

    def _busy(self, session_id):
        lock = getattr(self.plugin, "session_locks", {}).get(session_id)
        pending = getattr(self.plugin, "_has_pending_cleanup", None)
        return bool((lock is not None and lock.locked())
                    or (callable(pending) and pending(session_id))
                    or session_id in self._tasks)

    def _plugin_version(self):
        if self._plugin_version_cache is not None:
            return self._plugin_version_cache
        try:
            text = Path(__file__).with_name("metadata.yaml").read_text(encoding="utf-8")
            match = re.search(r'^version:\s*["\']?([^"\'\n]+)', text, re.MULTILINE)
            self._plugin_version_cache = match.group(1).strip() if match else ""
        except Exception:
            self._plugin_version_cache = ""
        return self._plugin_version_cache

    def snapshot(self):
        """构造严格白名单字段的只读 DTO，绝不导出插件原始配置字典或明文密钥。"""
        resource_pool = getattr(self.plugin, "_resource_pool", None)
        accounts = resource_pool._build_accounts_map() if resource_pool else {}
        # 快照为同步调用，仅在本次序列化期间复用脱敏表，异常也必须释放。
        if resource_pool:
            self._snapshot_secrets = sorted(set(resource_pool.all_secrets(accounts=accounts)), key=len, reverse=True)
        try:
            return self._snapshot(accounts)
        finally:
            self._snapshot_secrets = None

    def _snapshot(self, account_index):
        plugin = self.plugin
        pool = getattr(plugin, "_key_pool", None)
        usage = plugin._usage
        resource_pool = getattr(plugin, "_resource_pool", None)
        accounts = resource_pool.list_accounts(
            sandbox_sessions=plugin.sandbox_sessions, accounts=account_index,
        ) if resource_pool else []
        router = getattr(plugin, "_router", None)
        default_route = None
        if router:
            route = router.simulate(group_policy=plugin._group_provider_policy(),
                                    sandbox_sessions=plugin.sandbox_sessions, accounts=accounts)
            default_route = {
                "eligible": [a["account_id"] for a in [route["selected"], *route["backups"]] if a],
                "reason": "" if route["selected"] else router.unavailable_reason(route["rejected"]),
            }
        generated_at = time.time()
        order = list(getattr(pool, "_order", ()))
        labels = {identifier: f"Key #{index + 1}" for index, identifier in enumerate(order)}
        alias_getter = getattr(pool, "alias", None)
        aliases = {
            identifier: self._public_text(alias_getter(identifier), 40) if callable(alias_getter) else ""
            for identifier in order
        }
        counts = {"total": 0, "running": 0, "idle": 0, "paused": 0, "unknown": 0, "busy": 0}
        bound = {identifier: 0 for identifier in order}
        pending = {identifier: 0 for identifier in order}
        sessions = []
        known_groups = set(plugin._known_groups)
        records = list(getattr(plugin, "sandbox_sessions", {}).items())
        instance_billing = usage.instance_billed_seconds({
            session_id: _number(meta.get("created_at"))
            for session_id, meta in records
            if isinstance(session_id, str) and isinstance(meta, dict)
        }, now=generated_at)
        sandbox_counts = {}
        for _, meta in records:
            sandbox_id = meta.get("sandbox_id") if isinstance(meta, dict) else None
            if isinstance(sandbox_id, str) and sandbox_id:
                sandbox_counts[sandbox_id] = sandbox_counts.get(sandbox_id, 0) + 1
        for session_id, meta in records:
            if not isinstance(session_id, str) or not isinstance(meta, dict):
                continue
            group = plugin._session_group(session_id, meta)
            if self._valid_group(group):
                known_groups.add(group)
            state = meta.get("status")
            state = state if isinstance(state, str) and state in _SAFE_STATES else "unknown"
            busy = self._busy(session_id)
            sandbox_id = meta.get("sandbox_id")
            public_id = self._public_text(sandbox_id, 256)
            owner_known = self._owner_known(meta, accounts=account_index)
            identity_safe = (isinstance(sandbox_id, str) and bool(sandbox_id)
                             and len(sandbox_id) <= 256 and sandbox_id == public_id)
            ambiguous = isinstance(sandbox_id, str) and sandbox_counts.get(sandbox_id, 0) > 1
            try:
                version = self._version(session_id, meta)
            except (TypeError, ValueError):
                version = ""
            allowed = bool(identity_safe and owner_known and version and not busy
                           and not ambiguous
                           and not self._closed and not getattr(plugin, "_stopping", False))
            owner = meta.get("key_id")
            if isinstance(owner, str) and owner in bound:
                if sandbox_id:
                    bound[owner] += 1
                else:
                    pending[owner] += 1
            counts["total"] += 1
            counts[state if state in ("running", "paused", "idle") else "unknown"] += 1
            counts["busy"] += int(busy)
            blocked = ("busy" if busy else "owner_missing" if not owner_known
                       else "ambiguous_target" if ambiguous
                       else "identity_unconfirmed" if not identity_safe or not version
                       else "stopping" if not allowed else "")
            provider_id = plugin._session_provider_id(meta) if hasattr(plugin, "_session_provider_id") else "e2b"
            account_id = self._public_text(meta.get("account_id") or "", 80)
            automatic_standby = False
            provider_name = provider_id
            try:
                prov_obj = plugin._get_provider(provider_id)
                automatic_standby = bool(getattr(prov_obj, "automatic_standby", False))
                provider_name = prov_obj.display_name
                if hasattr(plugin, "_session_pause_mode"):
                    supports_pause = plugin._session_pause_mode(meta, provider=prov_obj) != PauseMode.NONE
                else:
                    supports_pause = prov_obj.capabilities.pause_mode != PauseMode.NONE
            except Exception:
                supports_pause = True
            acc = account_index.get(account_id or (LEGACY_E2B_ACCOUNT_ID if provider_id == "e2b" else ""))
            account_alias = self._public_text(acc["alias"], 60) if acc else ""
            key_label, key_alias = "原所属 Key 未记录或未配置", ""
            if owner_known and acc and acc["provider_id"] == provider_id:
                for pos, cred in enumerate(acc["credentials"], 1):
                    if owner in (cred["fingerprint"], cred["cred_id"]):
                        key_label = f"Key #{pos}"
                        key_alias = self._public_text(cred.get("alias") or "", 40)
                        break
            elif owner_known and isinstance(owner, str):
                key_label, key_alias = labels.get(owner, key_label), aliases.get(owner, "")
            sessions.append({
                "session_ref": self._reference(session_id),
                "history_ref": usage.ref("history", session_id)[:24],
                "billed_seconds_7d": instance_billing.get(session_id),
                "session_label": self._public_text(session_id),
                "provider_id": provider_id,
                "provider_name": provider_name,
                "account_id": account_id,
                "account_alias": account_alias,
                "sandbox_id": public_id,
                "version": version,
                "status": state,
                "busy": busy,
                "key_label": key_label,
                "key_alias": key_alias,
                "owner_known": owner_known,
                "last_active": max(0.0, _number(meta.get("last_active"))),
                "idle_at": max(0.0, _number(meta.get("idle_at"))),
                "automatic_standby": automatic_standby,
                "paused_at": max(0.0, _number(meta.get("paused_at"))),
                "created_at": max(0.0, _number(meta.get("created_at"))),
                "template": self._public_text(meta.get("template"), 120),
                "pending_files": _bounded_int(len(getattr(plugin, "session_files", {}).get(session_id) or ()), 0, 0, 1000),
                "uploaded_files": _bounded_int(len(getattr(plugin, "uploaded_session_files", {}).get(session_id) or ()), 0, 0, 1000),
                "generated_files": _bounded_int(len(getattr(plugin, "generated_files", {}).get(session_id) or ()), 0, 0, 1000),
                "can_pause": allowed and state not in INACTIVE_SESSION_STATES and supports_pause,
                "can_kill": allowed,
                "blocked_reason": blocked,
                "legacy_scope": bool(
                    getattr(plugin, "_is_legacy_group_session", lambda _sid: False)(session_id)
                ),
            })
        sessions.sort(key=lambda entry: (-entry["last_active"], entry["session_ref"]))
        now = time.monotonic()
        cooldowns = getattr(pool, "_cooldown_until", {})
        keys = [{
            "label": labels[identifier],
            "alias": aliases[identifier],
            "key_ref": self._key_ref(identifier),
            "cooldown_seconds": math.ceil(max(0.0, _number(cooldowns.get(identifier)) - now)),
            "bound_sessions": bound[identifier],
            "pending_creations": pending[identifier],
            "retired": identifier in pool.retired,
            "can_remove": (identifier in pool.retired and not bound[identifier] and not pending[identifier]
                           and identifier in self._cloud_empty_keys and now < self._findings_until),
            "available": pool._can_allocate(identifier, now),
        } for identifier in order]
        capacity = getattr(plugin, "_capacity", None)
        config = getattr(plugin, "config", None) or {}
        limit = _bounded_int(config_get(config, "max_running_sandboxes"),
                             DEFAULT_MAX_RUNNING_SANDBOXES, 1, 20)
        occupied = len(getattr(capacity, "occupied", ()))
        raw_scope = str(config_get(config, "sandbox_scope", DEFAULT_SANDBOX_SCOPE) or DEFAULT_SANDBOX_SCOPE).strip()
        scope = raw_scope if raw_scope in _SAFE_SCOPES else DEFAULT_SANDBOX_SCOPE
        return {
            "generated_at": generated_at,
            "source": "local_tracking_only",
            "panel_settings": public_settings(config),
            "counts": counts,
            "capacity": {
                "limit": limit,
                "occupied": occupied,
                "available": max(0, limit - occupied),
                "waiting": _bounded_int(getattr(capacity, "waiting", 0), 0, 0, 100),
                "max_queue": _bounded_int(config_get(config, "max_queue_size"),
                                          DEFAULT_MAX_QUEUE_SIZE, 0, 100),
                "wait_timeout_seconds": _bounded_int(config_get(config, "queue_wait_timeout"),
                                                     DEFAULT_QUEUE_WAIT_TIMEOUT, 1, 120),
                "runtime_limit": _bounded_int(getattr(capacity, "limit", limit), limit, 1, 20),
                "idle_pause_seconds": _bounded_int(config_get(config, "idle_pause_seconds"),
                                                   DEFAULT_IDLE_PAUSE_SECONDS, 5, 3600),
                "paused_retention_hours": _bounded_int(config_get(config, "paused_sandbox_retention_hours"),
                                                       DEFAULT_PAUSED_RETENTION_HOURS, 1, 720),
                "upload_limit_mb": _bounded_int(config_get(config, "max_upload_file_size_mb"),
                                                DEFAULT_MAX_UPLOAD_FILE_SIZE_MB, 1, 100),
                "return_file_limit_mb": _bounded_int(config_get(config, "max_return_file_size_mb"),
                                                     DEFAULT_MAX_RETURN_FILE_SIZE_MB, 1, MAX_RETURN_FILE_SIZE_MB),
                "sandbox_scope": scope,
            },
            "limits": {
                "whitelist_enabled": config_get(config, "enable_user_whitelist", True) is not False,
                "user_daily_calls": int(nonnegative(config_get(config, "user_daily_calls"))),
                "group_daily_calls": int(nonnegative(config_get(config, "group_daily_calls"))),
                "user_daily_runtime": int(nonnegative(config_get(config, "user_daily_runtime"))),
                "group_daily_runtime": int(nonnegative(config_get(config, "group_daily_runtime"))),
                "global_daily_runtime": int(nonnegative(config_get(config, "global_daily_runtime"))),
                "user_cooldown_seconds": int(nonnegative(config_get(config, "user_cooldown_seconds"))),
                "group_cooldown_seconds": int(nonnegative(config_get(config, "group_cooldown_seconds"))),
                "monthly_budget_usd": nonnegative(config_get(config, "monthly_budget_usd")),
            },
            "setup": {
                "whitelist_enabled": config_get(config, "enable_user_whitelist", True) is not False,
                "whitelist_size": (
                    len(plugin._normalize_user_whitelist())
                    if callable(getattr(plugin, "_normalize_user_whitelist", None))
                    else 0
                ),
                "proxy_configured": bool(str(config_get(config, "proxy") or "").strip()),
            },
            "plugin": {
                "version": self._plugin_version(),
                "uptime_seconds": max(0, int(time.time() - self._started_at)),
            },
            "keys": keys,
            "sessions": sessions,
            "usage": usage.overview(),
            "providers": resource_pool.list_providers_summary(
                sandbox_sessions=plugin.sandbox_sessions, all_accounts=accounts,
            ) if resource_pool else [],
            "accounts": accounts,
            "default_route": default_route,
            "routing": (
                plugin._router.get_routing_config()
                if getattr(plugin, "_router", None) is not None
                else {"strategy": "free_first", "allow_paid_fallback": False}
            ),
            "extensions": (
                plugin._providers.list_extensions(plugin._approved_extension_keys())
                if getattr(plugin, "_providers", None) is not None and hasattr(plugin, "_approved_extension_keys")
                else []
            ),
            "group_rules": self._export_group_rules(),
            "known_groups": sorted(group for group in known_groups if self._valid_group(group)),
            "known_platforms": self._known_platforms(known_groups),
        }

    def _export_group_rules(self):
        plugin = self.plugin
        policies = getattr(plugin, "_group_policies", None) or {}
        groups = sorted((set(plugin._group_rules) | set(policies)) & set(
            g for g in (set(plugin._group_rules) | set(policies)) if self._valid_group(g)
        ))
        items = []
        for group in groups:
            scope, admission, _ = plugin._group_rules.get(group, ("inherit", "inherit", 0))
            policy = str(policies.get(group) or "").strip()
            if (scope, admission, policy) == ("inherit", "inherit", ""):
                continue
            row = {"group": group, "scope": scope, "admission": admission}
            if policy:
                row["provider_policy"] = policy
            items.append(row)
        return items

    async def _action_body(self, request):
        if request.content_type is None or request.content_type.split(";", 1)[0].strip() != "application/json":
            raise PanelError("invalid_body", "操作请求必须使用 JSON。", 415)
        length = request.headers.get("Content-Length")
        if length is not None:
            try:
                if int(length) < 0 or int(length) > MAX_ACTION_BODY_BYTES:
                    raise ValueError
            except (TypeError, ValueError):
                raise PanelError("invalid_body", "操作请求体过大或无效。", 413) from None
        raw = await request.body()
        if not isinstance(raw, bytes) or len(raw) > MAX_ACTION_BODY_BYTES:
            raise PanelError("invalid_body", "操作请求体过大或无效。", 413)
        try:
            def unique_pairs(pairs):
                result = {}
                for key, value in pairs:
                    if key in result:
                        raise ValueError("duplicate key")
                    result[key] = value
                return result
            data = json.loads(raw, object_pairs_hook=unique_pairs)
        except (ValueError, UnicodeError):
            raise PanelError("invalid_body", "操作请求格式无效。", 422) from None
        fields = {"action", "session_ref", "expected_sandbox_id", "expected_version", "confirm"}
        if isinstance(data, dict) and isinstance(data.get("action"), str) and data["action"] in _MANAGEMENT_FIELDS:
            action = data["action"]
            required = _MANAGEMENT_FIELDS[action]
            optional = _OPTIONAL_MANAGEMENT_FIELDS.get(action, set())
            provided = set(data) - {"action"}
            if not required.issubset(provided) or not provided.issubset(required | optional):
                raise PanelError("invalid_body", "操作请求格式无效。", 422)
            return data
        if not isinstance(data, dict) or set(data) != fields or data.get("confirm") is not True:
            raise PanelError("confirmation_required", "请明确确认目标沙箱后再操作。", 422)
        if data["action"] not in ("pause", "kill"):
            raise PanelError("unsupported_action", "面板仅支持暂停或销毁已有沙箱。", 422)
        for field in ("session_ref", "expected_version"):
            if not isinstance(data[field], str) or not _HEX_TOKEN.fullmatch(data[field]):
                raise PanelError("invalid_target", "目标版本无效，请刷新面板。", 422)
        sandbox_id = data["expected_sandbox_id"]
        if not isinstance(sandbox_id, str) or not sandbox_id or len(sandbox_id) > 256:
            raise PanelError("invalid_target", "目标沙箱 ID 无效。", 422)
        return data

    def _target(self, data):
        for session_id, meta in list(self.plugin.sandbox_sessions.items()):
            if not isinstance(session_id, str) or not isinstance(meta, dict):
                continue
            if not hmac.compare_digest(self._reference(session_id), data["session_ref"]):
                continue
            try:
                valid_version = hmac.compare_digest(self._version(session_id, meta), data["expected_version"])
            except (TypeError, ValueError):
                valid_version = False
            if meta.get("sandbox_id") != data["expected_sandbox_id"] or not valid_version:
                raise PanelError("stale_target", "该会话的沙箱或版本已变化，请刷新后重新确认。")
            if self._public_text(meta["sandbox_id"], 256) != meta["sandbox_id"]:
                raise PanelError("invalid_target", "目标标识无法安全展示，已拒绝操作。")
            if not self._owner_known(meta):
                raise PanelError("owner_missing", "原所属 API Key 未记录或已移除，不能换 Key 操作。")
            if sum(isinstance(other, dict) and other.get("sandbox_id") == meta["sandbox_id"]
                   for other in self.plugin.sandbox_sessions.values()) != 1:
                raise PanelError("ambiguous_target", "目标沙箱存在重复会话记录，已拒绝操作。")
            return session_id
        raise PanelError("target_missing", "目标会话已不存在，请刷新面板。", 404)

    async def _perform(self, session_id, data):
        # 将完整会话锁作用域封装在 shield 任务内，确保浏览器断连不会中途打断正在执行的云端暂停/销毁
        async with self.plugin._session_operation(session_id):
            self._ensure_running()
            if self._target(data) != session_id:
                raise PanelError("stale_target", "目标会话已变化，请刷新面板。")
            if data["action"] == "pause":
                if not await self.plugin._finish_pause(session_id):
                    raise PanelError("pause_unconfirmed", "暂停尚未确认；会话记录与容量保留，请刷新后检查。", 502)
                meta = self.plugin.sandbox_sessions.get(session_id)
                if meta is not None and (meta.get("sandbox_id") != data["expected_sandbox_id"]
                                         or meta.get("status") not in INACTIVE_SESSION_STATES):
                    raise PanelError("pause_unconfirmed", "暂停状态尚未确认，请刷新后检查。", 502)
                outcome = meta["status"] if meta is not None else "already_missing"
            else:
                await self.plugin._kill_sandbox_by_id(session_id)
                if session_id in self.plugin.sandbox_sessions:
                    raise PanelError("kill_unconfirmed", "销毁状态尚未确认；记录保留，请刷新后检查。", 502)
                outcome = "killed"
        return {"action": data["action"], "sandbox_id": data["expected_sandbox_id"], "outcome": outcome}

    def _valid_group(self, value):
        return (isinstance(value, str) and _GROUP_ID.fullmatch(value) is not None
                and self._public_text(value, 256) == value)

    def _known_platforms(self, known_groups):
        """收集宿主已配置及历史出现过的平台实例 ID，辅助手动添加群聊例外。"""
        platforms = {}

        def add(pid, ptype=""):
            if not isinstance(pid, str):
                return
            clean_id = self._public_text(pid.strip(), 80)
            if not clean_id or _PLATFORM_ID.fullmatch(clean_id) is None or clean_id != pid.strip():
                return
            clean_type = self._public_text(str(ptype or "").strip(), 40)
            if clean_id not in platforms or (clean_type and not platforms[clean_id]):
                platforms[clean_id] = clean_type

        context = getattr(self.plugin, "context", None)
        get_config = getattr(context, "get_config", None)
        if callable(get_config):
            try:
                host_cfg = get_config() or {}
                for entry in host_cfg.get("platform", ()) or ():
                    if isinstance(entry, dict) and entry.get("enable", True) is not False:
                        add(entry.get("id"), entry.get("type", ""))
            except Exception:
                pass
        platform_mgr = getattr(context, "platform_manager", None)
        get_insts = getattr(platform_mgr, "get_insts", None)
        if callable(get_insts):
            try:
                for inst in get_insts() or ():
                    meta = getattr(inst, "meta", None)
                    meta_obj = meta() if callable(meta) else meta
                    add(getattr(meta_obj, "id", None), getattr(meta_obj, "name", ""))
            except Exception:
                pass
        for group in known_groups:
            if isinstance(group, str) and ":GroupMessage:" in group:
                add(group.split(":GroupMessage:", 1)[0])
        for group in getattr(self.plugin, "_group_rules", ()):
            if isinstance(group, str) and ":GroupMessage:" in group:
                add(group.split(":GroupMessage:", 1)[0])
        return [{"id": pid, "type": ptype} for pid, ptype in sorted(platforms.items())]

    def _diagnostics(self):
        plugin = self.plugin
        snapshot = self.snapshot()

        def installed(name):
            try:
                return package_version(name)
            except PackageNotFoundError:
                return ""

        try:
            host_version = getattr(import_module("astrbot"), "__version__", "")
        except ImportError:
            host_version = ""
        sdk = plugin._sandbox_sdk
        registry = getattr(plugin, "_providers", None)
        providers_diag = []
        if registry is not None:
            for prov in registry.list_providers():
                caps = prov.capabilities
                providers_diag.append({
                    "provider_id": prov.provider_id,
                    "available": prov.is_available(),
                    "pause_mode": caps.pause_mode.value,
                    "native_code_interpreter": caps.native_code_interpreter,
                    "inventory_list": caps.inventory_list,
                })
        usage = snapshot["usage"]
        # 诊断导出仅保留汇总指标，严格剔除含 key_ref 的分 Key 列表与单轮明细分项
        aggregate_usage = {
            k: v for k, v in usage.items() if k != "recent"
        }
        for win in ("day", "week"):
            if isinstance(aggregate_usage.get(win), dict):
                aggregate_usage[win] = {
                    k: v for k, v in aggregate_usage[win].items() if k != "keys"
                }
        return {
            "generated_at": snapshot["generated_at"],
            "versions": {"plugin": self._plugin_version(), "astrbot": self._public_text(host_version, 40) or installed("astrbot"),
                         "python": py_platform.python_version(),
                         "e2b": installed("e2b"), "e2b_code_interpreter": installed("e2b-code-interpreter")},
            "configuration": {
                "whitelist_enabled": config_get(plugin.config, "enable_user_whitelist", True) is not False,
                "whitelist_size": len(plugin._normalize_user_whitelist()),
                "default_scope": plugin._default_scope(),
                "history_retention_days": plugin._usage.history_retention_days,
                "group_rule_count": len(snapshot["group_rules"]),
                "proxy_configured": bool(str(config_get(plugin.config, "proxy") or "").strip()),
                "custom_template_configured": bool(str(config_get(plugin.config, "default_template") or "").strip()),
                "limits": {name: nonnegative(config_get(plugin.config, name)) for name, _, _, _ in LIMITS},
                "billing_preset": plugin._usage.billing_preset,
                "estimated_hourly_usd": plugin._usage.rate,
            },
            "runtime": {"uptime_seconds": snapshot["plugin"]["uptime_seconds"],
                        "capacity": snapshot["capacity"], "instances": snapshot["counts"],
                        "keys_configured": len(snapshot["keys"]),
                        "keys_retired": sum(key["retired"] for key in snapshot["keys"]),
                        "keys_cooling_down": sum(key["cooldown_seconds"] > 0 for key in snapshot["keys"]),
                        "sdk_capabilities": {
                            "async_sandbox": sdk is not None,
                            "list_query": bool(
                                sdk is not None and hasattr(sdk, "list")
                                and plugin._sandbox_query is not None
                                and plugin._sandbox_state is not None
                            ),
                            "pause": bool(sdk is not None and (hasattr(sdk, "pause") or hasattr(sdk, "beta_pause"))),
                        },
                        "providers": providers_diag},
            "recent_execution": aggregate_usage,
        }

    async def _run_cloud_check(self):
        self._findings.clear()
        self._cloud_empty_keys.clear()
        pool = self.plugin._key_pool
        candidates = pool.retired - {meta.get("key_id") for meta in self.plugin.sandbox_sessions.values()}
        try:
            findings, incomplete, incomplete_reasons, empty_keys = await asyncio.wait_for(self._cloud.scan(), timeout=24)
        except asyncio.TimeoutError:
            raise PanelError("cloud_timeout", "云端核对超时，请稍后重试。", 504) from None
        rows = []
        labels = {key: f"Key #{index + 1}" for index, key in enumerate(pool._order)}
        alias_getter = getattr(pool, "alias", None)
        aliases = {
            key: self._public_text(alias_getter(key), 40) if callable(alias_getter) else ""
            for key in pool._order
        }
        resource_pool = getattr(self.plugin, "_resource_pool", None)
        if resource_pool is not None:
            for target in resource_pool.inventory_targets():
                tid = target.get("key_id") or ""
                if tid and tid not in labels:
                    labels[tid] = f"{target.get('provider_id', 'cloud')} · {self._public_text(target.get('alias') or tid[-8:], 32)}"
                    aliases[tid] = self._public_text(target.get("alias") or "", 40)
        for finding in findings:
            kind, session, key, sandbox_id, state, target = finding
            public_id = self._public_text(sandbox_id, 256)
            ref = ""
            repairable_target = kind == "unconfirmed_missing" or (sandbox_id and public_id == sandbox_id)
            if target and repairable_target and not self._busy(session):
                ref = secrets.token_hex(32)
                self._findings[ref] = finding
            rows.append({"kind": kind, "session": self._public_text(session), "key_label": labels.get(key, key or ""),
                         "key_alias": aliases.get(key, ""), "sandbox_id": public_id, "cloud_state": state,
                         "finding_ref": ref})
        self._findings_until = time.monotonic() + 300
        self._cloud_empty_keys = candidates & empty_keys
        return {
            "findings": rows,
            "incomplete_keys": [labels.get(key, key or "unknown") for key in incomplete],
            "incomplete_details": [
                {"key_label": labels.get(key, key or "unknown"), "key_alias": aliases.get(key, ""),
                 "reason": incomplete_reasons.get(key, "network")}
                for key in incomplete
            ],
        }

    async def _management(self, data):
        self._ensure_running()
        action = data["action"]
        plugin = self.plugin
        usage = plugin._usage
        invalid = PanelError("invalid_body", "操作请求格式无效。", 422)
        if action == "history":
            session, key_ref, result, page = (data[name] for name in ("session", "key_ref", "result", "page"))
            if (not isinstance(session, str) or (session and not _HISTORY_SESSION.fullmatch(session))
                    or not isinstance(key_ref, str) or (key_ref and not _HEX_TOKEN.fullmatch(key_ref))
                    or result not in ("", "success", "failure", "timeout")
                    or type(page) is not int or not 0 <= page <= 100000):
                raise invalid
            rows, more, keys = usage.history_extended(session, key_ref, result, page)
            return {"rows": [{"started": ts, "session": ref, "key_ref": key, "result": outcome,
                              "seconds": duration, "reused": reused, "provider_id": pid, "account_id": aid}
                             for ts, ref, key, outcome, duration, reused, pid, aid in rows], "more": more, "keys": keys}
        if action == "diagnostics":
            return self._diagnostics()
        if action == "set_key":
            ref, retired = data["key_ref"], data["retired"]
            if not isinstance(ref, str) or not _HEX_TOKEN.fullmatch(ref) or type(retired) is not bool:
                raise invalid
            pool = plugin._key_pool
            key = next((key for key in pool._order if self._key_ref(key) == ref), None)
            if key is None:
                raise PanelError("key_missing", "该 Key 已不存在，请刷新面板。", 404)
            if self._cloud_lock.locked():
                raise PanelError("cloud_busy", "已有云端核对或处理正在进行，请稍后再试。")
            self._cloud_empty_keys.discard(key)
            usage.set_retired(key, retired)
            if retired:
                pool.retired.add(key)
            else:
                pool.retired.discard(key)
            return {"retired": retired}
        if action == "save_panel_settings":
            revision = data["expected_revision"]
            if not isinstance(revision, str) or not _HEX_TOKEN.fullmatch(revision):
                raise invalid
            try:
                return save_settings(plugin.config, data["changes"], revision)
            except ValueError:
                raise invalid from None
            except StaleSettingsError:
                raise PanelError("panel_settings_stale", "配置已在别处更新，请刷新后重试。", 409) from None
            except NotImplementedError:
                raise PanelError("panel_settings_readonly", "当前宿主仅支持在 AstrBot 插件配置页保存。", 409) from None
            except (OSError, RuntimeError):
                raise PanelError("panel_settings_save_failed", "保存失败，原配置未更改。", 503) from None
        if action == "set_group":
            group, scope, admission = (data[name] for name in ("group", "scope", "admission"))
            provider_policy = data.get("provider_policy", "")
            if (not self._valid_group(group) or scope not in ("inherit", "session", "group_member", "disabled")
                    or admission not in ("inherit", "all") or (scope == "disabled" and admission != "inherit")
                    or not isinstance(provider_policy, str) or len(provider_policy) > 120):
                raise invalid
            if group in plugin._active_groups:
                raise PanelError("group_busy", "该群还有操作进行中，请稍后保存。")
            if scope != "disabled" and provider_policy:
                kind, target = plugin._router.parse_policy(provider_policy)
                if kind == "account" and not plugin._resource_pool.get_internal_account(target):
                    raise PanelError("account_not_found", "目标供应商账号不存在或不支持此操作。", 404)
                if kind == "provider" and not plugin._providers.get(target):
                    raise PanelError("provider_not_found", "未找到指定的云沙箱供应商。", 404)
            plugin.set_group_rule(group, scope, admission)
            if ("provider_policy" in data or scope == "disabled") and hasattr(plugin, "set_group_policy"):
                plugin.set_group_policy(group, "" if scope == "disabled" else provider_policy)
            return {"saved": True}
        if action in (
            "set_provider_enabled", "save_account", "delete_account",
            "add_credential", "update_credential", "remove_credential", "test_account",
            "calibrate_quota", "set_routing", "simulate_routing", "set_extension",
        ):
            return await self._manage_multi_provider(action, data, invalid)
        if self._cloud_lock.locked():
            raise PanelError("cloud_busy", "已有云端核对或处理正在进行，请稍后再试。")
        async with self._cloud_lock:
            if action == "cloud_check":
                return await self._run_cloud_check()
            ref = data["finding_ref"]
            if data["confirm"] is not True or not isinstance(ref, str) or not _HEX_TOKEN.fullmatch(ref):
                raise invalid
            finding = self._findings.get(ref) if time.monotonic() < self._findings_until else None
            if finding is None:
                raise PanelError("cloud_stale_target", "核对结果已失效，请重新核对。")
            try:
                await self._cloud.repair(finding)
            except CloudTargetChanged:
                raise PanelError("cloud_stale_target", "核对结果已失效，请重新核对。") from None
            self._findings.pop(ref, None)
            return {"repaired": True}

    async def _manage_multi_provider(self, action, data, invalid):
        plugin = self.plugin
        pool = getattr(plugin, "_resource_pool", None)
        router = getattr(plugin, "_router", None)
        if pool is None or router is None:
            raise PanelError("unsupported_action", "此面板不支持该操作。", 422)

        if action == "set_provider_enabled":
            pid = str(data.get("provider_id") or "").strip()
            state = str(data.get("state") or "").strip()
            if not pid or state not in ("enabled", "draining", "disabled"):
                raise invalid
            if plugin._providers.get(pid) is None:
                raise PanelError("provider_not_found", "未找到指定的云沙箱供应商。", 404)
            pool.set_provider_state(pid, state)
            return {"provider_id": pid, "state": state}

        if action == "save_account":
            pid = str(data.get("provider_id") or "").strip()
            alias = str(data.get("alias") or "").strip()
            if not pid or not alias or len(alias) > 60:
                raise invalid
            prov_obj = plugin._providers.get(pid)
            if prov_obj is None:
                raise PanelError("provider_not_found", "未找到指定的云沙箱供应商。", 404)
            options = data.get("options") if "options" in data else {}
            if not isinstance(options, dict):
                raise invalid
            bool_keys = {"allow_private_endpoint"}
            for field in getattr(prov_obj, "config_schema", ()) or ():
                if isinstance(field, dict) and field.get("type") in ("bool", "boolean"):
                    fname = str(field.get("key") or field.get("name") or "")
                    if fname:
                        bool_keys.add(fname)
            for opt_k, opt_v in options.items():
                if opt_k in bool_keys and type(opt_v) is not bool:
                    raise invalid
            lane = str(data.get("lane") or "free").strip()
            state = str(data.get("state") or "enabled").strip()
            priority = data.get("priority", 100)
            if lane not in ("free", "paid") or state not in ("enabled", "draining", "disabled", "exhausted"):
                raise invalid
            if type(priority) is not int or not 1 <= priority <= 9999:
                raise invalid
            api_key = str(data.get("api_key") or "").strip()
            key_alias = str(data.get("key_alias") or "").strip()
            account_id = str(data.get("account_id") or "").strip()
            if len(account_id) > 80 or len(api_key) > 512 or len(key_alias) > 40:
                raise invalid
            billing_mode = str(data.get("billing_mode") or "free_tier").strip()[:32]
            try:
                saved = pool.save_account(
                    provider_id=pid,
                    alias=alias,
                    account_id=account_id,
                    lane=lane,
                    priority=priority,
                    state=state,
                    billing_mode=billing_mode,
                    options=options,
                    api_key=api_key,
                    key_alias=key_alias,
                )
            except ValueError as exc:
                msg = str(exc)
                if "配置" in msg:
                    raise PanelError("account_readonly", "遗留或静态配置账号的密钥请在插件配置中修改。", 409) from None
                raise PanelError("account_not_found", "目标供应商账号不存在或不支持此操作。", 404) from None
            return {"saved": True, "account_id": saved["account_id"]}

        if action == "delete_account":
            acc_id = str(data.get("account_id") or "").strip()
            if not acc_id:
                raise invalid
            if pool.get_internal_account(acc_id) is None:
                raise PanelError("account_not_found", "目标供应商账号不存在或不支持此操作。", 404)
            try:
                pool.delete_account(acc_id, sandbox_sessions=plugin.sandbox_sessions)
            except ResourceInUseError as exc:
                raise PanelError("account_in_use", str(exc), 409) from None
            except ValueError:
                raise PanelError("account_readonly", "遗留或静态配置账号的密钥请在插件配置中修改。", 409) from None
            return {"deleted": True}

        if action == "add_credential":
            acc_id = str(data.get("account_id") or "").strip()
            secret = str(data.get("secret") or "").strip()
            alias = str(data.get("alias") or "").strip()
            if not acc_id or not secret or len(secret) > 512 or len(alias) > 40:
                raise invalid
            if pool.get_internal_account(acc_id) is None:
                raise PanelError("account_not_found", "目标供应商账号不存在或不支持此操作。", 404)
            try:
                cred_id = pool.add_credential(account_id=acc_id, secret=secret, alias=alias)
            except ValueError:
                raise PanelError("account_readonly", "遗留或静态配置账号的密钥请在插件配置中修改。", 409) from None
            return {"cred_id": cred_id}

        if action == "update_credential":
            acc_id = str(data.get("account_id") or "").strip()
            cred_id = str(data.get("cred_id") or "").strip()
            has_alias = "alias" in data
            has_retired = "retired" in data
            if not acc_id or not cred_id or (not has_alias and not has_retired):
                raise invalid
            alias = None
            if has_alias:
                if not isinstance(data["alias"], str) or len(data["alias"].strip()) > 40:
                    raise invalid
                alias = data["alias"].strip()
            retired = None
            if has_retired:
                if type(data["retired"]) is not bool:
                    raise invalid
                retired = data["retired"]
            if pool.get_internal_account(acc_id) is None:
                raise PanelError("account_not_found", "目标供应商账号不存在或不支持此操作。", 404)
            try:
                pool.update_credential(account_id=acc_id, cred_id=cred_id, alias=alias, retired=retired)
            except ValueError as exc:
                msg = str(exc)
                if "配置" in msg:
                    raise PanelError("account_readonly", "遗留或静态配置账号的密钥请在插件配置中修改。", 409) from None
                raise PanelError("credential_not_found", "目标凭据不存在。", 404) from None
            return {"updated": True}

        if action == "remove_credential":
            acc_id = str(data.get("account_id") or "").strip()
            cred_id = str(data.get("cred_id") or "").strip()
            if not acc_id or not cred_id:
                raise invalid
            if pool.get_internal_account(acc_id) is None:
                raise PanelError("account_not_found", "目标供应商账号不存在或不支持此操作。", 404)
            try:
                pool.remove_credential(
                    account_id=acc_id, cred_id=cred_id, sandbox_sessions=plugin.sandbox_sessions,
                )
            except KeyError:
                raise PanelError("credential_not_found", "该账号中没有此凭据。", 404) from None
            except ResourceInUseError as exc:
                raise PanelError("credential_in_use", str(exc), 409) from None
            except ValueError:
                raise PanelError("account_readonly", "遗留或静态配置账号的密钥请在插件配置中修改。", 409) from None
            return {"removed": True}

        if action == "calibrate_quota":
            acc_id = str(data.get("account_id") or "").strip()
            raw_val = data.get("remaining_usd")
            if not acc_id:
                raise invalid
            if raw_val is not None and (isinstance(raw_val, bool) or not isinstance(raw_val, (int, float)) or not math.isfinite(float(raw_val)) or float(raw_val) < 0):
                raise invalid
            if pool.get_internal_account(acc_id) is None:
                raise PanelError("account_not_found", "目标供应商账号不存在或不支持此操作。", 404)
            pool.calibrate_quota(acc_id, raw_val)
            return {"calibrated": True}

        if action == "test_account":
            acc_id = str(data.get("account_id") or "").strip()
            req_cred_id = str(data.get("cred_id") or "").strip() if "cred_id" in data else ""
            if not acc_id or ("cred_id" in data and not isinstance(data.get("cred_id"), str)):
                raise invalid
            acc = pool.get_internal_account(acc_id)
            if acc is None:
                raise PanelError("account_not_found", "目标供应商账号不存在或不支持此操作。", 404)
            provider = plugin._get_provider(acc["provider_id"])
            creds = [c for c in (acc.get("credentials") or ()) if c.get("secret")]
            target_cred = None
            if req_cred_id:
                target_cred = next(
                    (
                        c for c in creds
                        if c.get("cred_id") == req_cred_id
                        or c.get("fingerprint") == req_cred_id
                        or self._key_ref(c.get("fingerprint") or "") == req_cred_id
                    ),
                    None,
                )
                if target_cred is None:
                    raise PanelError("credential_not_found", "目标凭据不存在。", 404)
            else:
                active_creds = [c for c in creds if not c.get("retired")] or creds
                target_cred = active_creds[0] if active_creds else None
            if target_cred is None:
                pool.record_health(acc_id, ok=False, error="未配置有效凭据")
                return {"ok": False, "error": "未配置有效凭据", "latency_ms": 0}
            secret = target_cred["secret"]
            proxy = str(config_get(plugin.config, "proxy", "") or "").strip()
            started = time.monotonic()
            ok = False
            err_msg = ""
            quota_payload = {}
            try:
                res = await asyncio.wait_for(
                    provider.test_connection(api_key=secret, proxy=proxy, options=acc.get("options") or {}),
                    timeout=15,
                )
                ok = bool(res.get("ok")) if isinstance(res, dict) else bool(res)
                if isinstance(res, dict):
                    if isinstance(res.get("quota"), dict):
                        quota_payload = dict(res["quota"])
                    elif any(k in res for k in ("saved_count", "running_count", "paused_count", "remaining_usd", "fleet_counts")):
                        quota_payload = {
                            k: v for k, v in res.items()
                            if k not in ("ok", "provider_id", "latency_ms", "error", "message", "raw")
                        }
                if not ok:
                    err_msg = pool.redact(res.get("error") or res.get("message") or "连通性测试失败") if isinstance(res, dict) else "连通性测试失败"
                elif provider.capabilities.quota_query and not quota_payload:
                    try:
                        q_res = await asyncio.wait_for(
                            provider.query_quota(api_key=secret, proxy=proxy, options=acc.get("options") or {}),
                            timeout=10,
                        )
                        if isinstance(q_res, dict):
                            quota_payload = {k: v for k, v in q_res.items() if k != "raw"}
                    except Exception:
                        pass
            except Exception as exc:
                ok = False
                err_msg = pool.redact(f"{type(exc).__name__}: {exc}")[:160]
            latency_ms = max(0, int((time.monotonic() - started) * 1000))
            pool.record_health(acc_id, ok=ok, error=err_msg, quota_payload=quota_payload)
            pool.record_credential_health(
                acc_id,
                target_cred.get("fingerprint") or "",
                ok=ok,
                latency_ms=latency_ms,
                error=err_msg,
            )
            return {"ok": ok, "error": err_msg, "latency_ms": latency_ms, "quota": quota_payload}

        if action == "set_routing":
            strategy = str(data.get("strategy") or "").strip()
            allow_paid = data.get("allow_paid_fallback")
            if strategy not in ("free_first", "priority", "round_robin", "least_loaded") or type(allow_paid) is not bool:
                raise invalid
            mode = data.get("paid_mode", "mixed" if allow_paid else "off")
            if mode not in ("off", "fallback", "mixed") or (mode != "off") != allow_paid:
                raise invalid
            return router.set_routing_config(strategy=strategy, allow_paid_fallback=allow_paid, paid_mode=mode)

        if action == "simulate_routing":
            group = str(data.get("group") or "").strip()
            if group and not self._valid_group(group):
                raise invalid
            policy = plugin._group_provider_policy(group=group) if hasattr(plugin, "_group_provider_policy") else ""
            return router.simulate(group_id=group, group_policy=policy, sandbox_sessions=plugin.sandbox_sessions)

        if action == "set_extension":
            pkg = str(data.get("package") or "").strip()
            ep = str(data.get("entry_point") or "").strip()
            approved = data.get("approved")
            if not pkg or not ep or ":" in pkg or ":" in ep or len(pkg) > 120 or len(ep) > 120 or type(approved) is not bool:
                raise PanelError("extension_invalid", "外部扩展名称或加载审批参数无效。", 422)
            ext_key = f"{pkg}:{ep}"
            current = list(plugin._approved_extension_keys()) if hasattr(plugin, "_approved_extension_keys") else []
            if approved and ext_key not in current:
                current.append(ext_key)
            elif not approved:
                current = [item for item in current if item != ext_key]
            with plugin._usage.db:
                plugin._usage.set_setting("approved_extensions", json.dumps(current, ensure_ascii=False))
            plugin._sync_extensions()
            return {"extensions": plugin._providers.list_extensions(plugin._approved_extension_keys())}

        raise invalid

    async def handle_action(self, request):
        try:
            self._authorize(request)
            if request.method != "POST":
                raise PanelError("method_not_allowed", "此接口仅支持 POST。", 405)
            data = await self._action_body(request)
            self._ensure_running()
            if data["action"] in _MANAGEMENT_FIELDS:
                is_readonly = data["action"] in _READONLY_MANAGEMENT_ACTIONS
                data = await self._run_action(object(), self._management(data), readonly=is_readonly)
                return self._reply(data)
            session_id = self._target(data)
            if self._busy(session_id):
                raise PanelError("session_busy", "该会话正在执行或清理，请稍后刷新；操作不会排队。")
            return self._reply(await self._run_action(session_id, self._perform(session_id, data)))
        except PanelError as exc:
            return self._reply(error=exc)
        except SandboxBusyError:
            return self._reply(error=PanelError("session_busy", "该会话正在执行或清理，操作未排队。"))
        except Exception:
            return self._reply(error=PanelError("operation_failed", "云端操作未确认；请刷新面板检查，勿重复提交。", 502))
