"""E2B 官方云沙箱 Provider 适配器及 SandboxHandle 封装。"""

import asyncio
import inspect
import re
import time

from ..constants import DEFAULT_UPLOAD_DIR, DEFAULT_WORK_DIR, PLUGIN_NAME, SANDBOX_API_TIMEOUT
from ..file_transfer import validate_http_url

_E2B_DOMAIN_RE = re.compile(r"^[a-zA-Z0-9.\[\]-]+(?::\d{1,5})?\Z")
from .base import (
    CapabilityFlags,
    CloudSandboxInfo,
    PauseMode,
    ProviderErrorKind,
    SandboxHandle,
    SandboxProvider,
)


def _extract_raw_sandbox_id(sandbox) -> str:
    """兼容从原始 E2B 对象或 mock 对象的不同属性提取沙箱 ID。"""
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


class E2BSandboxHandle(SandboxHandle):
    """封装 E2B AsyncSandbox（或单测 FakeSandbox），保留属性透明代理以兼容既有调用。"""

    def __init__(
        self,
        raw_sandbox,
        *,
        provider_id: str = "e2b",
        work_dir: str = DEFAULT_WORK_DIR,
        upload_dir: str = DEFAULT_UPLOAD_DIR,
        capabilities: CapabilityFlags | None = None,
    ):
        self.raw = raw_sandbox
        self.provider_id = provider_id
        self.work_dir = work_dir
        self.upload_dir = upload_dir
        self.sandbox_id = _extract_raw_sandbox_id(raw_sandbox)
        if capabilities is None:
            has_pause = any(
                getattr(raw_sandbox, name, None) is not None
                for name in ("pause", "beta_pause")
            )
            capabilities = CapabilityFlags(
                native_code_interpreter=True,
                pause_mode=PauseMode.MEMORY_AND_DISK if has_pause else PauseMode.NONE,
                reconnect=True,
                extend_timeout=getattr(raw_sandbox, "set_timeout", None) is not None,
                inventory_list=True,
                metadata_filter=True,
                quota_query=False,
                custom_template=True,
            )
        self.capabilities = capabilities

    def __getattr__(self, name: str):
        # 透明代理未重写的底层属性（如 metadata、commands、files、state），保障旧测试无缝兼容
        return getattr(self.raw, name)

    async def run_command(self, command: str, timeout: int = 60):
        return await self.raw.commands.run(command, timeout=timeout)

    async def run_python_native(
        self,
        code: str,
        *,
        timeout: int,
        on_stdout=None,
        on_stderr=None,
        on_result=None,
    ):
        return await self.raw.run_code(
            code,
            on_stdout=on_stdout,
            on_stderr=on_stderr,
            on_result=on_result,
            timeout=timeout,
        )

    async def read_bytes(self, remote_path: str, timeout: int = 30) -> bytes:
        content = await asyncio.wait_for(
            self.raw.files.read(remote_path, format="bytes", request_timeout=timeout),
            timeout=timeout,
        )
        if not isinstance(content, (bytes, bytearray, memoryview)):
            raise TypeError("E2B files.read(format='bytes') returned non-binary content")
        return bytes(content)

    async def write_bytes(self, remote_path: str, content: bytes) -> None:
        await self.raw.files.write(remote_path, content)

    async def pause(self):
        for method_name in ("pause", "beta_pause"):
            pause_method = getattr(self.raw, method_name, None)
            if pause_method is None:
                continue
            result = pause_method()
            if inspect.isawaitable(result):
                await result
            return method_name
        raise RuntimeError(
            "Current E2B SDK does not support pause(). Upgrade to a newer E2B SDK with sandbox persistence support."
        )

    async def set_timeout(self, seconds: int) -> bool:
        setter = getattr(self.raw, "set_timeout", None)
        if setter is None:
            return False
        result = setter(seconds)
        if inspect.isawaitable(result):
            await result
        return True


def ensure_sandbox_handle(
    sandbox,
    *,
    provider_id: str = "e2b",
    work_dir: str = DEFAULT_WORK_DIR,
    upload_dir: str = DEFAULT_UPLOAD_DIR,
) -> SandboxHandle:
    """将已有或原生/Mock 沙箱对象归一化为 SandboxHandle。"""
    if isinstance(sandbox, SandboxHandle):
        return sandbox
    return E2BSandboxHandle(
        sandbox,
        provider_id=provider_id,
        work_dir=work_dir,
        upload_dir=upload_dir,
    )


class E2BProvider(SandboxProvider):
    """基于官方 e2b-code-interpreter / e2b SDK 的内置默认 Provider。"""

    provider_id = "e2b"
    display_name = "E2B"
    api_version = "1"
    work_dir = DEFAULT_WORK_DIR
    upload_dir = DEFAULT_UPLOAD_DIR
    min_create_interval_seconds = 1.05
    free_tier_summary = "一次性 $100 赠金（Hobby 上限 20 并发 · 单次 1 小时）"
    default_lane = "one_time_credit"
    config_schema = (
        {"name": "template", "label": "默认模板", "type": "string", "placeholder": "留空使用默认代码解释器镜像"},
        {"name": "domain", "label": "自定义域名", "type": "string", "placeholder": "例如 e2b.dev（留空使用默认）"},
        {"name": "api_url", "label": "自定义 API URL", "type": "string", "placeholder": "留空使用官方控制面"},
        {"name": "allow_private_endpoint", "label": "允许私网端点", "type": "bool", "default": False},
    )

    def __init__(self, sdk_getter, query_getter=None, state_getter=None, entrypoint_caller=None):
        # 通过动态 getter 读取 SDK 类，确保单测中 patch.object(main, "AsyncSandbox", ...) 实时生效
        self._sdk_getter = sdk_getter
        self._query_getter = query_getter or (lambda: None)
        self._state_getter = state_getter or (lambda: None)
        self._entrypoint_caller = entrypoint_caller

    @staticmethod
    def _endpoint_kwargs(options: dict | None) -> dict:
        opts = options or {}
        extra: dict = {}
        domain = str(opts.get("domain") or "").strip()
        api_url = str(opts.get("api_url") or opts.get("base_url") or "").strip()
        allow_private = opts.get("allow_private_endpoint") is True
        if domain:
            if not _E2B_DOMAIN_RE.fullmatch(domain):
                raise ValueError(f"Invalid E2B domain: {domain!r}")
            if not allow_private:
                validate_http_url(f"https://{domain}")
            extra["domain"] = domain
        if api_url:
            if not allow_private:
                validate_http_url(api_url)
            extra["api_url"] = api_url
        return extra

    def _invoke_entrypoint(
        self, method, kwargs: dict, call_timeout: int, action_name: str,
        on_start=None, check_available=None,
    ):
        if self._entrypoint_caller is not None:
            return self._entrypoint_caller(
                method,
                kwargs,
                call_timeout=call_timeout,
                action_name=action_name,
                on_start=on_start,
                check_available=check_available,
            )
        return self.call_entrypoint(
            method,
            kwargs,
            call_timeout=call_timeout,
            action_name=action_name,
            on_start=on_start,
            check_available=check_available,
        )

    def _sdk(self):
        return self._sdk_getter()

    def is_available(self) -> bool:
        return self._sdk() is not None

    @property
    def capabilities(self) -> CapabilityFlags:
        sdk = self._sdk()
        query = self._query_getter()
        state = self._state_getter()
        has_pause = bool(sdk is not None and (hasattr(sdk, "pause") or hasattr(sdk, "beta_pause")))
        has_list = bool(
            sdk is not None and hasattr(sdk, "list") and query is not None and state is not None
        )
        return CapabilityFlags(
            native_code_interpreter=True,
            pause_mode=PauseMode.MEMORY_AND_DISK if has_pause else PauseMode.NONE,
            reconnect=bool(sdk is not None and getattr(sdk, "connect", None) is not None),
            extend_timeout=True,
            inventory_list=has_list,
            metadata_filter=has_list,
            quota_query=False,
            custom_template=True,
        )

    def api_error_status(self, exc: BaseException) -> int | None:
        status = getattr(exc, "status_code", None)
        if status is not None:
            return status
        match = re.match(r"^(\d{3}):", str(exc))
        return int(match.group(1)) if match else None

    def classify_error(self, exc: BaseException) -> ProviderErrorKind:
        if isinstance(exc, (asyncio.TimeoutError, TimeoutError)):
            return ProviderErrorKind.TIMEOUT
        status = self.api_error_status(exc)
        name = type(exc).__name__
        if status == 404 or name in ("NotFoundException", "SandboxNotFoundException", "SandboxNotFoundError"):
            return ProviderErrorKind.NOT_FOUND
        if status in (401, 403) or name == "AuthenticationException":
            return ProviderErrorKind.AUTH
        if status == 402:
            return ProviderErrorKind.QUOTA_EXHAUSTED
        if status == 429 or name == "RateLimitException":
            return ProviderErrorKind.RATE_LIMITED
        if status in (400, 409, 422) or name == "InvalidArgumentException":
            return ProviderErrorKind.BAD_REQUEST
        if name in ("TimeoutException", "SandboxTimeoutError"):
            return ProviderErrorKind.TIMEOUT
        if status is not None and status >= 500:
            return ProviderErrorKind.NETWORK
        return ProviderErrorKind.UNKNOWN

    def is_activation_rejected(self, exc: BaseException) -> bool:
        status = self.api_error_status(exc)
        name = type(exc).__name__
        return (
            bool(getattr(exc, "activation_rejected", False))
            or status in (400, 401, 402, 403, 404, 409, 422, 429)
            or name in ("AuthenticationException", "RateLimitException", "InvalidArgumentException")
        )

    async def call_entrypoint(
        self,
        method,
        kwargs: dict,
        call_timeout: int,
        action_name: str,
        on_start=None,
        check_available=None,
    ):
        """按 SDK 方法签名过滤参数，并处理 E2B 429 退避重试与未发出 RPC 标记。"""
        filtered_kwargs = {k: v for k, v in kwargs.items() if v is not None}
        try:
            signature = inspect.signature(method)
            if not any(
                param.kind == inspect.Parameter.VAR_KEYWORD
                for param in signature.parameters.values()
            ):
                filtered_kwargs = {
                    key: value
                    for key, value in filtered_kwargs.items()
                    if key in signature.parameters
                }
        except (TypeError, ValueError):
            pass

        activation_rejected = False

        async def invoke():
            nonlocal activation_rejected
            deadline = time.monotonic() + call_timeout
            for attempt in range(3):
                if attempt == 0 and on_start:
                    # 在实际执行 RPC 边界持久化激活意图，并根据准入预留动态收缩 timeout
                    granted = on_start()
                    if granted is not None and "timeout" in filtered_kwargs:
                        filtered_kwargs["timeout"] = granted
                elif on_start and action_name in ("create", "beta_create") and check_available is not None:
                    check_available()
                activation_rejected = False
                try:
                    result = method(**filtered_kwargs)
                    return await result if inspect.isawaitable(result) else result
                except Exception as exc:
                    rate_limited = (
                        self.api_error_status(exc) == 429
                        or type(exc).__name__ == "RateLimitException"
                    )
                    if not rate_limited or attempt == 2:
                        raise
                    activation_rejected = True
                    response = getattr(exc, "response", None)
                    headers = getattr(exc, "headers", None) or getattr(response, "headers", {})
                    try:
                        delay = max(float(headers.get("Retry-After", 1.1 * (attempt + 1))), 1.05)
                    except (TypeError, ValueError):
                        delay = 1.1 * (attempt + 1)
                    if delay >= deadline - time.monotonic():
                        raise
                    try:
                        await asyncio.sleep(delay)
                    except asyncio.CancelledError as cancelled:
                        # 429 明确拒绝后的等待期间没有在途 RPC，标记已拒绝以便外层安全清理
                        cancelled.activation_rejected = True
                        raise
            raise RuntimeError(f"E2B SDK {action_name} retry limit reached.")

        try:
            return await asyncio.wait_for(invoke(), timeout=call_timeout)
        except (asyncio.CancelledError, asyncio.TimeoutError) as exc:
            # 保留重试休眠期间尚未发出新 RPC 的标记
            if activation_rejected:
                exc.activation_rejected = True
            raise

    async def create(
        self,
        *,
        api_key: str,
        timeout: int,
        proxy: str = "",
        template: str = "",
        metadata: dict | None = None,
        on_start=None,
        check_available=None,
        options: dict | None = None,
    ) -> SandboxHandle:
        sdk = self._sdk()
        if sdk is None:
            raise RuntimeError("self._sandbox_sdk class not found.")

        create_kwargs = {
            "api_key": api_key,
            "timeout": timeout,
            "proxy": proxy or None,
            "template": template or None,
            "metadata": metadata,
            **self._endpoint_kwargs(options),
        }
        create_method = getattr(sdk, "create", None)
        beta_create = getattr(sdk, "beta_create", None)
        supports_lifecycle = False
        if create_method:
            try:
                supports_lifecycle = "lifecycle" in inspect.signature(create_method).parameters
            except (TypeError, ValueError):
                pass
        if supports_lifecycle:
            create_kwargs["lifecycle"] = {"on_timeout": "pause", "auto_resume": False}
            method, action_name = create_method, "create"
        elif beta_create is not None:
            create_kwargs["auto_pause"] = True
            method, action_name = beta_create, "beta_create"
        elif create_method is not None:
            method, action_name = create_method, "create"
        else:
            raise RuntimeError("Current E2B SDK does not support sandbox creation.")

        raw = await self._invoke_entrypoint(
            method,
            create_kwargs,
            call_timeout=SANDBOX_API_TIMEOUT,
            action_name=action_name,
            on_start=on_start,
            check_available=check_available,
        )
        return self._wrap_handle(raw)

    async def connect(
        self,
        *,
        api_key: str,
        sandbox_id: str,
        timeout: int,
        proxy: str = "",
        options: dict | None = None,
    ) -> SandboxHandle:
        sdk = self._sdk()
        if sdk is None:
            raise RuntimeError("self._sandbox_sdk class not found.")
        connect_method = getattr(sdk, "connect", None)
        if connect_method is None:
            raise RuntimeError(
                "Current E2B SDK does not support reconnecting sandboxes. Upgrade the E2B SDK first."
            )
        connect_kwargs = {
            "sandbox_id": sandbox_id,
            "api_key": api_key,
            "proxy": proxy or None,
            "timeout": timeout,
            **self._endpoint_kwargs(options),
        }
        raw = await self._invoke_entrypoint(
            connect_method,
            connect_kwargs,
            call_timeout=SANDBOX_API_TIMEOUT,
            action_name="connect",
        )
        return self._wrap_handle(raw)

    async def pause_by_id(
        self, *, api_key: str, sandbox_id: str, proxy: str = "", options: dict | None = None,
    ):
        sdk = self._sdk()
        pause_method = getattr(sdk, "pause", None) or getattr(sdk, "beta_pause", None) if sdk else None
        if pause_method is None:
            raise RuntimeError("The E2B SDK does not support pausing a sandbox by ID.")
        return await self._invoke_entrypoint(
            pause_method,
            {
                "sandbox_id": sandbox_id,
                "api_key": api_key,
                "proxy": proxy or None,
                **self._endpoint_kwargs(options),
            },
            SANDBOX_API_TIMEOUT,
            "pause",
        )

    async def kill_by_id(
        self, *, api_key: str, sandbox_id: str, proxy: str = "", options: dict | None = None,
    ):
        sdk = self._sdk()
        if sdk is None:
            raise RuntimeError("self._sandbox_sdk class not found.")
        return await self._invoke_entrypoint(
            sdk.kill,
            {
                "sandbox_id": sandbox_id,
                "api_key": api_key,
                "proxy": proxy or None,
                **self._endpoint_kwargs(options),
            },
            SANDBOX_API_TIMEOUT,
            "kill",
        )

    async def get_info(
        self,
        *,
        api_key: str,
        sandbox_id: str,
        proxy: str = "",
        timeout: int = SANDBOX_API_TIMEOUT,
        options: dict | None = None,
    ) -> CloudSandboxInfo | None:
        sdk = self._sdk()
        if sdk is None:
            raise RuntimeError("self._sandbox_sdk class not found.")
        try:
            info = await self._invoke_entrypoint(
                sdk.get_info,
                {
                    "sandbox_id": sandbox_id,
                    "api_key": api_key,
                    "proxy": proxy or None,
                    **self._endpoint_kwargs(options),
                },
                timeout,
                "get_info",
            )
        except Exception as exc:
            if self.is_not_found(exc):
                return None
            raise
        return self._to_cloud_info(info)

    async def list_instances(
        self,
        *,
        api_key: str,
        proxy: str = "",
        metadata: dict | None = None,
        options: dict | None = None,
    ) -> tuple[list[CloudSandboxInfo], bool]:
        sdk = self._sdk()
        query_cls = self._query_getter()
        state_cls = self._state_getter()
        if sdk is None or query_cls is None or state_cls is None or not hasattr(sdk, "list"):
            raise RuntimeError("E2B SDK list/query API is unavailable.")
        opts = {"api_key": api_key, **self._endpoint_kwargs(options)}
        if proxy:
            opts["proxy"] = proxy
        paginator = sdk.list(
            query=query_cls(
                metadata={"plugin": PLUGIN_NAME, **(metadata or {})},
                state=[state_cls.RUNNING, state_cls.PAUSED],
            ),
            **opts,
        )
        if inspect.isawaitable(paginator):
            paginator = await paginator
        matches = []
        for _ in range(10):
            if not paginator.has_next:
                break
            items = await paginator.next_items()
            matches.extend(self._to_cloud_info(item) for item in items)
        return matches, not paginator.has_next

    async def test_connection(
        self, *, api_key: str, proxy: str = "", options: dict | None = None,
    ) -> dict:
        if not self.is_available():
            return {"ok": False, "provider_id": self.provider_id, "error": "SDK 未安装"}
        started = time.monotonic()
        caps = self.capabilities
        if caps.inventory_list:
            instances, complete = await self.list_instances(
                api_key=api_key, proxy=proxy, options=options,
            )
            latency_ms = round((time.monotonic() - started) * 1000.0, 1)
            running_count = sum(1 for item in instances if item.state == "running")
            paused_count = sum(1 for item in instances if item.state == "paused")
            return {
                "ok": True,
                "provider_id": self.provider_id,
                "latency_ms": latency_ms,
                "running_count": running_count,
                "paused_count": paused_count,
                "saved_count": len(instances) if complete else None,
            }
        return {"ok": True, "provider_id": self.provider_id, "latency_ms": 0.0}

    def _to_cloud_info(self, info) -> CloudSandboxInfo:
        state_obj = getattr(info, "state", None)
        raw_state = getattr(state_obj, "value", state_obj)
        state = raw_state if raw_state in ("running", "paused") else "unknown"
        return CloudSandboxInfo(
            sandbox_id=str(getattr(info, "sandbox_id", "") or ""),
            state=state,
            metadata=dict(getattr(info, "metadata", None) or {}),
            end_at=getattr(info, "end_at", None),
            provider_id=self.provider_id,
        )

    def _wrap_handle(self, raw_sandbox) -> E2BSandboxHandle:
        if isinstance(raw_sandbox, E2BSandboxHandle):
            return raw_sandbox
        caps = self.capabilities
        if getattr(raw_sandbox, "set_timeout", None) is None and caps.extend_timeout:
            caps = CapabilityFlags(
                native_code_interpreter=caps.native_code_interpreter,
                pause_mode=caps.pause_mode,
                reconnect=caps.reconnect,
                extend_timeout=False,
                inventory_list=caps.inventory_list,
                metadata_filter=caps.metadata_filter,
                quota_query=caps.quota_query,
                custom_template=caps.custom_template,
            )
        return E2BSandboxHandle(
            raw_sandbox,
            provider_id=self.provider_id,
            work_dir=self.work_dir,
            upload_dir=self.upload_dir,
            capabilities=caps,
        )
