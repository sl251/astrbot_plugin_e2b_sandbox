"""AstrBot 多云沙箱插件主入口：工具注册、消息附件记忆、系统提示词注入与生命周期路由。"""

import asyncio
import json
import time
from collections import defaultdict
from pathlib import Path

from astrbot.api import logger, star
from astrbot.api.event import AstrMessageEvent, filter
from astrbot.api.provider import ProviderRequest

from .api_keys import ApiKeyPool
from .constants import (
    DEFAULT_SANDBOX_TIMEOUT,
    DEFAULT_UPLOAD_DIR,
    DEFAULT_WORK_DIR,
    INACTIVE_SESSION_STATES,
    MAX_SESSION_FILE_COUNT,
    PLUGIN_NAME as PLUGIN_NAME,
)
from .execution_policy import (
    LEGACY_TOOL_NAMES,
    apply_execution_policy,
    cloud_instructions,
    expose_cloud_tools,
    has_legacy_persona,
)
from .executor import ExecutorMixin
from .media_handler import MediaMixin
from .providers import (
    BlaxelProvider,
    E2BCompatibleProvider,
    E2BProvider,
    FreestyleProvider,
    PauseMode,
    ProviderRegistry,
)
from .python_worker import ManagedPythonWorker
from .resource_pool import ResourcePool
from .router import SandboxRouter
from .runtime_capacity import RuntimeCapacity
# 保留现有集成辅助与单测依赖的公开符号导出
from .sandbox_bootstrap import FONT_SETUP_CODE as FONT_SETUP_CODE
from .sandbox_manager import SandboxManagerMixin
from .session_store import SessionStoreMixin
from .tools import (
    CreateSandboxTool,
    KillSandboxTool,
    ListFilesTool,
    PauseSandboxTool,
    ResumeSandboxTool,
    RunPythonCodeTool,
    SandboxStatusTool,
    SendFileTool,
    sandbox_action,
)
from .usage_store import UsageStore
from .utils import config_get, migrate_legacy_grouped_config
from .web_panel import WebPanel

try:
    from astrbot.core.utils.astrbot_path import get_astrbot_data_path
except ImportError:
    get_astrbot_data_path = None

try:
    from e2b_code_interpreter import AsyncSandbox
except ImportError:
    try:
        from e2b import AsyncSandbox
    except ImportError:
        AsyncSandbox = None

try:
    from e2b import SandboxQuery, SandboxState
except ImportError:
    SandboxQuery = SandboxState = None


class Main(SandboxManagerMixin, SessionStoreMixin, ExecutorMixin, MediaMixin, star.Star):
    def __init__(self, context: star.Context, config=None):
        super().__init__(context)
        self.config = config or {}
        try:
            migrate_legacy_grouped_config(self.config)
        except Exception as exc:
            logger.warning(f"[E2B] 迁移旧版平铺配置失败，将继续使用兼容读取: {exc}")
        self._key_pool = ApiKeyPool(self.config)
        self.code_hashes = defaultdict(str)
        self.code_hash_timestamps = {}
        self.session_files = defaultdict(list)
        self.uploaded_session_files = defaultdict(list)
        self._verified_sandbox_packages = {}
        self._file_event_ids = {}
        self.generated_files = defaultdict(list)
        self.sent_file_signatures = defaultdict(set)
        self.session_last_access = {}
        self.session_locks = {}
        self.sandbox_sessions = {}
        self._plugin_data_dir = self._get_plugin_data_dir()
        self._sandbox_state_path = self._plugin_data_dir / "sandbox_sessions.json"
        self._load_sandbox_sessions()
        ledger = self._plugin_data_dir / "management.sqlite3"
        upgrading = ledger.exists() or self._sandbox_state_path.exists()
        self._usage = UsageStore(ledger, self.config)
        try:
            # 保持已有安装的宿主资源标识，包含“全部工具”人格的权限和禁用设置。
            namespace = self._usage.setting("registered_tool_prefix")
            if not namespace:
                namespace = "e2b" if upgrading or has_legacy_persona(context) else "cloud"
                with self._usage.db:
                    self._usage.set_setting("registered_tool_prefix", namespace)
            self._legacy_registration = namespace == "e2b"
            self._usage.prune()
            self._key_pool.retired = self._usage.retired_keys()
            self._group_rules, self._default_scope_epoch = self._usage.load_groups(self._default_scope())
            self._group_policies = self._usage.load_group_policies()
            self._known_groups = dict.fromkeys(self._usage.load_known_groups())
            self._active_groups = defaultdict(int)
            self._pending_runtime = {}
            self._active_account_runs = {}
            self._capacity = RuntimeCapacity(
                occupied=(
                    session_id for session_id, meta in self.sandbox_sessions.items()
                    if meta.get("status") not in INACTIVE_SESSION_STATES
                )
            )
            self._creation_lock = asyncio.Lock()
            self._next_creation_time = 0.0
            self._maintenance_task = None
            self._cleanup_tasks = set()
            self._inflight_tasks = set()
            self._operation_completions = set()
            self._session_cleanup_tasks = {}
            self._last_expired_cleanup = None
            self._last_usage_cleanup = time.monotonic()
            self._stopping = False
            self._python_worker = ManagedPythonWorker()
            self._worker_pids = {}
            self._providers = self._build_provider_registry()
            self._sync_extensions()
            self._resource_pool = ResourcePool(self.config, self._usage, self._key_pool, self._providers)
            self._router = SandboxRouter(self.config, self._usage, self._providers, self._resource_pool)
            self._register_llm_tools()
            # 可选 WebUI 管理面板：旧版宿主缺少鉴权插件页面 API 时自动安全降级，不影响聊天功能
            self._web_panel = WebPanel(self)
        except BaseException:
            self._usage.close()
            raise

    async def initialize(self):
        await super().initialize()
        self._web_panel.register()

    async def terminate(self):
        # 先停止接收面板新请求，再等待沙箱管理器排空进行中的锁内操作并收尾暂停
        self._stopping = True
        await self._web_panel.close()
        try:
            await super().terminate()
        finally:
            self._usage.close()

    def _track_task(self, task, bucket):
        bucket.add(task)
        task.add_done_callback(bucket.discard)
        return task

    @property
    def _sandbox_sdk(self):
        return AsyncSandbox

    @property
    def _sandbox_query(self):
        return SandboxQuery

    @property
    def _sandbox_state(self):
        return SandboxState

    @property
    def _host_data_path(self):
        return get_astrbot_data_path

    def _default_provider_id(self) -> str:
        """读取默认新建会话所使用的云沙箱 Provider；缺省与未注册配置回退至 e2b。"""
        configured = str(config_get(getattr(self, "config", None), "default_provider", "") or "").strip()
        if configured:
            registry = getattr(self, "_providers", None)
            if registry is not None and registry.get(configured) is not None:
                return configured
        return "e2b"

    def _approved_extension_keys(self) -> list[str]:
        """合并插件配置与控制台 SQLite 中批准的外部 Provider 扩展名。"""
        approved: list[str] = []
        raw_cfg = config_get(self.config, "approved_extensions", [])
        if isinstance(raw_cfg, (list, tuple)):
            approved.extend(str(x).strip() for x in raw_cfg if str(x).strip())
        try:
            raw_db = self._usage.setting("approved_extensions", "")
            if raw_db:
                parsed = json.loads(raw_db)
                if isinstance(parsed, list):
                    approved.extend(str(x).strip() for x in parsed if str(x).strip())
        except Exception:
            pass
        return list(dict.fromkeys(approved))

    def _sync_extensions(self):
        try:
            result = self._providers.sync_approved_extensions(self._approved_extension_keys())
            errors = getattr(self._providers, "_extension_errors", {})
            for ext_key in result.get("failed", ()):
                logger.warning(f"[E2B] 外部 Provider 扩展 {ext_key} 加载失败（已隔离）: {errors.get(ext_key, '')}")
        except Exception as exc:
            logger.warning(f"[E2B] 同步外部 Provider 扩展失败: {exc}")

    def _build_provider_registry(self) -> ProviderRegistry:
        """构建内置多云 Provider 注册表，保证默认适配器及测试补丁延迟绑定一致。"""
        registry = ProviderRegistry()
        registry.register(
            E2BProvider(
                sdk_getter=lambda: self._sandbox_sdk,
                query_getter=lambda: self._sandbox_query,
                state_getter=lambda: self._sandbox_state,
                entrypoint_caller=lambda *args, **kwargs: self._call_sandbox_entrypoint(*args, **kwargs),
            )
        )
        registry.register(FreestyleProvider())
        registry.register(
            E2BCompatibleProvider(
                sdk_getter=lambda: self._sandbox_sdk,
                query_getter=lambda: self._sandbox_query,
                state_getter=lambda: self._sandbox_state,
                entrypoint_caller=lambda *args, **kwargs: self._call_sandbox_entrypoint(*args, **kwargs),
            )
        )
        registry.register(BlaxelProvider())
        return registry

    def _get_provider(self, provider_id=None):
        """按 provider_id 获取已注册的云沙箱 Provider，缺省回退至内置 E2B。"""
        target = str(provider_id or "e2b").strip() or "e2b"
        registry = getattr(self, "_providers", None)
        if registry is None:
            registry = self._build_provider_registry()
            self._providers = registry
        return registry.require(target)

    def _session_work_dirs(self, session_id=None):
        """解析指定会话当前绑定的 (work_dir, upload_dir)。"""
        sessions = getattr(self, "sandbox_sessions", None)
        meta = sessions.get(session_id, {}) if (session_id and isinstance(sessions, dict)) else {}
        if isinstance(meta, dict):
            meta_work = meta.get("work_dir")
            meta_upload = meta.get("upload_dir")
            if meta_work and meta_upload:
                return meta_work, meta_upload
        if meta:
            provider_id = self._session_provider_id(meta) if hasattr(self, "_session_provider_id") else "e2b"
        elif hasattr(self, "_default_provider_id"):
            provider_id = self._default_provider_id()
        else:
            provider_id = "e2b"
        try:
            provider = self._get_provider(provider_id)
            return provider.work_dir, provider.upload_dir
        except Exception:
            return DEFAULT_WORK_DIR, DEFAULT_UPLOAD_DIR

    def _register_llm_tools(self):
        tools = [
            RunPythonCodeTool(plugin=self),
            CreateSandboxTool(plugin=self),
            ResumeSandboxTool(plugin=self),
            PauseSandboxTool(plugin=self),
            KillSandboxTool(plugin=self),
            SandboxStatusTool(plugin=self),
            ListFilesTool(plugin=self),
            SendFileTool(plugin=self),
        ]
        add_tools = getattr(self.context, "add_llm_tools", None)
        if add_tools is None:
            raise RuntimeError("Current AstrBot version does not support context.add_llm_tools().")
        if self._legacy_registration:
            legacy = {new: old for old, new in LEGACY_TOOL_NAMES.items()}
            for tool in tools:
                tool.name = legacy[tool.name]
        add_tools(*tools)

    @filter.event_message_type(filter.EventMessageType.ALL)
    async def remember_session_files(self, event: AstrMessageEvent):
        group = self._group_identity(event)
        if group:
            is_new_group = group not in self._known_groups
            self._known_groups[group] = None
            if len(self._known_groups) > 500:
                self._known_groups.pop(next(iter(self._known_groups)))
            if is_new_group:
                try:
                    self._usage.remember_group(group)
                except Exception:
                    logger.warning("[E2B] Could not persist known group identity.")
        if not self._is_user_allowed(event):
            return

        session_id = self._get_session_id(event)
        await self._cleanup_expired_sessions()
        if not self._session_access_current(event, session_id):
            return
        self._mark_session_active(event)
        files = self._extract_event_files(event)
        if not files:
            return

        files = await self._hydrate_component_files(event, files)
        if not self._session_access_current(event, session_id):
            return
        now = time.time()
        for item in files:
            item["awaiting_upload"] = True
            item["cached_at"] = now

        # 保留此前消息尚未上传且未同名冲突的待传附件，支持连续发送多份文档后再发文字提问
        existing_pending = [
            prev for prev in self.session_files.get(session_id, ())
            if prev.get("awaiting_upload") is True
            and prev.get("name") not in {f.get("name") for f in files}
        ]
        self.session_files[session_id] = (existing_pending + files)[-MAX_SESSION_FILE_COUNT:]
        self._file_event_ids[session_id] = self._event_token(event)
        logger.info(
            f"[E2B] Cached {len(self.session_files[session_id])} file(s) for session {session_id}"
        )
        logger.debug(f"[E2B] Cached file names: {[meta.get('name') for meta in self.session_files[session_id]]}")

    @sandbox_action
    async def create_session_sandbox(self, event: AstrMessageEvent, template: str = ""):
        denied_message = self._get_user_access_denied_message(event)
        if denied_message:
            return denied_message

        session_id = self._get_session_id(event)
        await self._cleanup_expired_sessions()
        self._mark_session_active(event)

        async with self._session_operation(session_id, event):
            denied = self._usage.check_admit(*self._usage_subjects(event))
            if denied:
                return denied
            _, sandbox_meta, notice = await self._get_or_create_session_sandbox(
                event=event,
                template=template,
                timeout=DEFAULT_SANDBOX_TIMEOUT,
                create_if_missing=True,
                session_id=session_id,
                charge_call=True,
            )
            message = notice or "Sandbox is ready."
            return (
                f"{message}\n"
                f"Sandbox ID: {sandbox_meta['sandbox_id']}\n"
                f"Status: {sandbox_meta.get('status', 'running')}\n"
                f"Template: {sandbox_meta.get('template') or '(default)'}"
            )

    @sandbox_action
    async def resume_session_sandbox(self, event: AstrMessageEvent):
        denied_message = self._get_user_access_denied_message(event)
        if denied_message:
            return denied_message

        session_id = self._get_session_id(event)
        await self._cleanup_expired_sessions()
        self._mark_session_active(event)

        async with self._session_operation(session_id, event):
            if session_id in self.sandbox_sessions:
                denied = self._usage.check_admit(*self._usage_subjects(event))
                if denied:
                    return denied
            sandbox, sandbox_meta, notice = await self._get_or_create_session_sandbox(
                event=event,
                timeout=DEFAULT_SANDBOX_TIMEOUT,
                create_if_missing=False,
                session_id=session_id,
                charge_call=True,
            )
            if sandbox is None:
                return "No sandbox exists for this session."
            return (
                f"{notice or 'Sandbox resumed.'}\n"
                f"Sandbox ID: {sandbox_meta['sandbox_id']}\n"
                "Status: running"
            )

    @sandbox_action
    async def pause_session_sandbox(self, event: AstrMessageEvent):
        denied_message = self._get_user_access_denied_message(event)
        if denied_message:
            return denied_message

        session_id = self._get_session_id(event)
        await self._cleanup_expired_sessions()
        self._mark_session_active(event)

        async with self._session_operation(session_id, event):
            sandbox_meta = self.sandbox_sessions.get(session_id)
            if not sandbox_meta:
                return "No sandbox exists for this session."
            if sandbox_meta.get("status") == "paused":
                return f"Sandbox is already paused.\nSandbox ID: {sandbox_meta['sandbox_id']}"
            provider = self._get_provider(self._session_provider_id(sandbox_meta))
            if self._session_pause_mode(sandbox_meta, provider=provider) == PauseMode.NONE:
                return (
                    "This sandbox provider does not support pausing. "
                    "Kill the sandbox or wait for idle cleanup."
                )

            if not await self._finish_pause(session_id):
                return "Error: Pause could not be confirmed. The slot is retained and cleanup will retry."
            if session_id not in self.sandbox_sessions:
                return "Sandbox no longer exists; its local record was removed."
            if sandbox_meta.get("status") == "idle":
                return (
                    f"Sandbox ID: {sandbox_meta['sandbox_id']}\n"
                    "Local slot released. The provider manages standby. Cloud pause and billing are unconfirmed."
                )
            mode = self._session_pause_mode(sandbox_meta, provider=provider)
            detail = (
                "Disk is preserved. In-memory variables may be lost."
                if mode == PauseMode.DISK_ONLY else "Memory and disk are preserved."
            )
            return f"Sandbox paused.\nSandbox ID: {sandbox_meta['sandbox_id']}\n{detail}"

    @sandbox_action
    async def kill_session_sandbox(self, event: AstrMessageEvent):
        denied_message = self._get_user_access_denied_message(event)
        if denied_message:
            return denied_message

        session_id = self._get_session_id(event)
        await self._cleanup_expired_sessions()
        self._mark_session_active(event)

        async with self._session_operation(session_id, event):
            sandbox_meta = self.sandbox_sessions.get(session_id)
            if not sandbox_meta:
                return "No sandbox exists for this session."

            await self._kill_sandbox_by_id(session_id)
            return f"Sandbox killed.\nSandbox ID: {sandbox_meta['sandbox_id']}"

    @sandbox_action
    async def get_session_sandbox_status(self, event: AstrMessageEvent):
        denied_message = self._get_user_access_denied_message(event)
        if denied_message:
            return denied_message

        session_id = self._get_session_id(event)
        await self._cleanup_expired_sessions()
        self._mark_session_active(event)

        async with self._session_operation(session_id, event):
            await self._refresh_session_state(session_id)
        sandbox_meta = self.sandbox_sessions.get(session_id)
        if not sandbox_meta or not sandbox_meta.get("sandbox_id"):
            return "No sandbox exists for this session."

        work_dir, upload_dir = self._session_work_dirs(session_id)
        pause_mode = self._session_pause_mode(sandbox_meta)
        status = sandbox_meta.get("status", "unknown")
        if status == "idle":
            status = "idle (local slot released, provider-managed standby, cloud activity unconfirmed)"
        last_active = sandbox_meta.get("last_active", 0)
        last_active_text = (
            time.strftime("%Y-%m-%d %H:%M:%S", time.localtime(last_active))
            if last_active
            else "unknown"
        )
        return (
            f"Sandbox ID: {sandbox_meta['sandbox_id']}\n"
            f"Provider: {self._session_provider_id(sandbox_meta)}\n"
            f"Work directory: {work_dir}\nUpload directory: {upload_dir}\n"
            f"Pause mode: {pause_mode.value}\n"
            f"Status: {status}\n"
            f"Template: {sandbox_meta.get('template') or '(default)'}\n"
            f"Last active: {last_active_text}"
        )

    async def e2b_list_files(self, event: AstrMessageEvent, query: str = ""):
        """List unexpired generated exports cached for the current session."""
        denied_message = self._get_user_access_denied_message(event)
        if denied_message:
            return denied_message
        session_id = self._get_session_id(event)
        self._mark_session_active(event)
        generated_files = self._live_cached_exports(session_id)
        if not generated_files:
            return "No generated files are currently cached for this session."

        lines = []
        for index, file_meta in enumerate(generated_files, start=1):
            lines.append(
                f"{index}. {file_meta['name']} ({file_meta['size']} bytes, source: {file_meta['remote_path']})"
            )
        return "Cached generated files:\n" + "\n".join(lines)

    async def e2b_send_file(
        self,
        event: AstrMessageEvent,
        file_name: str = "",
        file_index: int = 0,
        name: str = "",
    ):
        """按文件名或从 1 开始的序号向当前聊天发送一份已缓存的生成文件。"""
        denied_message = self._get_user_access_denied_message(event)
        if denied_message:
            return denied_message
        session_id = self._get_session_id(event)
        self._mark_session_active(event)
        generated_files = self._live_cached_exports(session_id)
        if not generated_files:
            return "No generated files are currently cached for this session."

        if not file_name and name:
            file_name = name

        selected = None
        normalized_name = self._basename(file_name).lower().strip() if file_name else ""
        if normalized_name:
            requested = file_name.strip()
            if "/" in requested:
                selected = next((item for item in generated_files if item.get("remote_path") == requested), None)
            else:
                selected = next((item for item in generated_files if item["name"].lower() == normalized_name), None)
                if selected is None:
                    matches = [
                        item for item in generated_files
                        if self._basename(item.get("remote_path", "")).lower() == normalized_name
                    ]
                    if len(matches) > 1:
                        return "Error: Ambiguous file name. Use the source path or cached export index."
                    selected = matches[0] if matches else None

        if normalized_name and selected is None:
            return "Error: Requested file name was not found. Use an exact cached export name."
        if not normalized_name and file_index != 0:
            try:
                idx = int(file_index)
                if isinstance(file_index, bool) or idx != float(file_index) or not 1 <= idx <= len(generated_files):
                    raise ValueError
            except (TypeError, ValueError, OverflowError):
                return "Error: Invalid file index. Use a 1-based cached export index."
            selected = generated_files[idx - 1]

        if selected is None and len(generated_files) == 1:
            selected = generated_files[0]
        if selected is None:
            return "Error: Multiple files are available. Specify a cached export name or index."

        local_path = Path(selected["local_path"])
        if not local_path.exists():
            return f"Cached file not found on disk: {selected['name']}"

        signature = selected.get("signature")
        if signature in self.sent_file_signatures[session_id]:
            return f"File already sent in this session: {selected['name']}"

        async with self._group_operation(event, session_id):
            await self._send_local_file(event, local_path, selected["name"])
            if signature:
                self.sent_file_signatures[session_id].add(signature)
        return f"Sent file to user: {selected['name']}"

    @filter.on_llm_request()
    async def inject_file_hint(self, event: AstrMessageEvent, req: ProviderRequest):
        req.system_prompt = req.system_prompt or ""
        expose_cloud_tools(req, self)
        if self._get_user_access_denied_message(event):
            req.system_prompt += (
                "\n\n[System Notice] The cloud sandbox plugin is disabled for this user or group. "
                "Do not call its tools in this conversation."
            )
            return

        if not apply_execution_policy(self.context, event, req, self.config, logger):
            return

        instructions = cloud_instructions(req.func_tool)
        if instructions not in req.system_prompt:
            req.system_prompt += "\n\n" + instructions

        # 首轮路由尚未确定，重试也可能更换供应商。只在执行时才解析真实目录。
        session_id = self._get_session_id(event)
        pending = []
        for meta in self._get_pending_files(event):
            try:
                filename = self._attachment_filename(meta["name"])
            except (KeyError, TypeError, ValueError):
                continue
            pending.append(f"- os.path.join(SANDBOX_UPLOAD_DIR, {filename!r})")

        sections = []
        if pending:
            sections.append(
                "Pending attachments will be uploaded before execution. Import os and use "
                "the Python variable SANDBOX_UPLOAD_DIR for the actual upload directory:\n"
                + "\n".join(pending)
            )
        if session_id in getattr(self, "sandbox_sessions", {}):
            uploaded = getattr(self, "uploaded_session_files", {}).get(session_id, ())
            if uploaded:
                sections.append(
                    "Files previously uploaded to this session:\n"
                    + "\n".join(f"- {path!r}" for path in uploaded)
                )
        if sections:
            hint = "\n\n[Cloud sandbox files]\n" + "\n".join(sections)
            if hint not in req.system_prompt:
                req.system_prompt += hint
