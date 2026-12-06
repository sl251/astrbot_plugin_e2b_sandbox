"""E2B 兼容协议云沙箱 Provider 适配器（支持 Novita AI Agent Sandbox 与自定义兼容网关）。"""

import re
import time

from ..constants import DEFAULT_UPLOAD_DIR, DEFAULT_WORK_DIR
from ..file_transfer import validate_http_url
from .base import CapabilityFlags, CloudSandboxInfo, PauseMode, SandboxHandle
from .e2b import E2BProvider, E2BSandboxHandle

_DOMAIN_RE = re.compile(r"^[a-zA-Z0-9.-]+(?::\d{1,5})?\Z")

COMPATIBLE_PRESETS = {
    "novita": {
        "label": "Novita AI（Phoenix 默认）",
        "domain": "us-phx-1.sandbox.novita.ai",
        "pause_mode": PauseMode.MEMORY_AND_DISK.value,
        "native_code_interpreter": True,
        "inventory_list": True,
    },
    "novita_legacy": {
        "label": "Novita AI（Virginia 旧版）",
        "domain": "sandbox.novita.ai",
        "pause_mode": PauseMode.MEMORY_AND_DISK.value,
        "native_code_interpreter": True,
        "inventory_list": True,
    },
    "custom": {
        "label": "自定义 E2B 兼容网关",
        "domain": "",
        "pause_mode": PauseMode.MEMORY_AND_DISK.value,
        "native_code_interpreter": True,
        "inventory_list": True,
    },
}


class E2BCompatibleProvider(E2BProvider):
    """基于 E2B SDK 兼容协议扩展的多端点适配器，开箱内置 Novita AI 与自建网关支持。"""

    provider_id = "e2b_compatible"
    display_name = "E2B 兼容 / Novita"
    api_version = "1"
    work_dir = DEFAULT_WORK_DIR
    upload_dir = DEFAULT_UPLOAD_DIR
    min_create_interval_seconds = 0.5
    free_tier_summary = "Novita Free 5 并发/1h（支持自定义域与自建 E2B 兼容端点）"
    default_lane = "monthly_free"
    config_schema = (
        {
            "name": "preset",
            "label": "预设渠道",
            "type": "select",
            "options": [
                {"value": "novita", "label": "Novita AI (us-phx-1)"},
                {"value": "novita_legacy", "label": "Novita AI (v1)"},
                {"value": "custom", "label": "自定义 E2B 兼容网关"},
            ],
            "default": "novita",
        },
        {"name": "domain", "label": "兼容域名 (domain)", "type": "string", "placeholder": "us-phx-1.sandbox.novita.ai"},
        {"name": "api_url", "label": "API URL（可选覆盖）", "type": "string", "placeholder": "https://..."},
        {"name": "work_dir", "label": "工作目录", "type": "string", "placeholder": DEFAULT_WORK_DIR},
        {"name": "upload_dir", "label": "上传目录", "type": "string", "placeholder": DEFAULT_UPLOAD_DIR},
        {"name": "native_code_interpreter", "label": "原生 Python 内核", "type": "bool", "default": True},
        {
            "name": "pause_mode",
            "label": "休眠语义",
            "type": "select",
            "options": [
                {"value": "memory_and_disk", "label": "内存+磁盘"},
                {"value": "disk_only", "label": "仅保盘"},
                {"value": "none", "label": "不支持暂停"},
            ],
            "default": "memory_and_disk",
        },
        {"name": "inventory_list", "label": "支持列表对账", "type": "bool", "default": True},
        {"name": "allow_private_endpoint", "label": "允许私网端点", "type": "bool", "default": False},
    )

    def resolve_options(self, options: dict | None = None) -> dict:
        """合并预设默认值并执行端点/域名 SSRF 安全校验。"""
        raw = dict(options or {})
        preset_id = str(raw.get("preset") or "").strip()
        if not preset_id and not raw.get("domain") and not raw.get("api_url") and not raw.get("base_url"):
            preset_id = "novita"
        preset = COMPATIBLE_PRESETS.get(preset_id, {})
        resolved = {**preset, **raw}

        domain = str(resolved.get("domain") or "").strip()
        if domain and not _DOMAIN_RE.fullmatch(domain):
            raise ValueError(f"Invalid E2B compatible domain: {domain!r}")
        if domain in ("127.0.0.1", "localhost") or domain.startswith(("127.0.0.1:", "localhost:", "10.", "192.168.")):
            if not resolved.get("allow_private_endpoint"):
                validate_http_url(f"https://{domain}")

        api_url = str(resolved.get("api_url") or resolved.get("base_url") or "").strip()
        if api_url:
            if not resolved.get("allow_private_endpoint"):
                validate_http_url(api_url)
            resolved["api_url"] = api_url
        return resolved

    def capabilities_for(self, options: dict | None = None) -> CapabilityFlags:
        """按账户显式配置计算实际能力声明，支持降级至托管 Python Worker 或无 Pause。"""
        base = super().capabilities
        opts = self.resolve_options(options) if options else {}
        pause_raw = str(opts.get("pause_mode") or base.pause_mode.value).strip()
        try:
            pause_mode = PauseMode(pause_raw)
        except ValueError:
            pause_mode = base.pause_mode
        native_py = bool(opts.get("native_code_interpreter", base.native_code_interpreter))
        inv_list = bool(opts.get("inventory_list", base.inventory_list))
        return CapabilityFlags(
            native_code_interpreter=native_py,
            pause_mode=pause_mode,
            reconnect=bool(opts.get("reconnect", base.reconnect)),
            extend_timeout=bool(opts.get("extend_timeout", base.extend_timeout)),
            inventory_list=inv_list,
            metadata_filter=inv_list and bool(opts.get("metadata_filter", base.metadata_filter)),
            quota_query=False,
            custom_template=bool(opts.get("custom_template", base.custom_template)),
        )

    def _wrap_for_options(self, raw_handle, options: dict | None) -> E2BSandboxHandle:
        opts = self.resolve_options(options)
        work_dir = str(opts.get("work_dir") or self.work_dir).strip() or self.work_dir
        upload_dir = str(opts.get("upload_dir") or self.upload_dir).strip() or self.upload_dir
        raw_obj = raw_handle.raw if isinstance(raw_handle, E2BSandboxHandle) else raw_handle
        return E2BSandboxHandle(
            raw_obj,
            provider_id=self.provider_id,
            work_dir=work_dir,
            upload_dir=upload_dir,
            capabilities=self.capabilities_for(opts),
        )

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
        opts = self.resolve_options(options)
        handle = await super().create(
            api_key=api_key,
            timeout=timeout,
            proxy=proxy,
            template=template,
            metadata=metadata,
            on_start=on_start,
            check_available=check_available,
            options=opts,
        )
        return self._wrap_for_options(handle, opts)

    async def connect(
        self,
        *,
        api_key: str,
        sandbox_id: str,
        timeout: int,
        proxy: str = "",
        options: dict | None = None,
    ) -> SandboxHandle:
        opts = self.resolve_options(options)
        handle = await super().connect(
            api_key=api_key,
            sandbox_id=sandbox_id,
            timeout=timeout,
            proxy=proxy,
            options=opts,
        )
        return self._wrap_for_options(handle, opts)

    async def pause_by_id(
        self, *, api_key: str, sandbox_id: str, proxy: str = "", options: dict | None = None,
    ):
        opts = self.resolve_options(options)
        return await super().pause_by_id(
            api_key=api_key, sandbox_id=sandbox_id, proxy=proxy, options=opts,
        )

    async def kill_by_id(
        self, *, api_key: str, sandbox_id: str, proxy: str = "", options: dict | None = None,
    ):
        opts = self.resolve_options(options)
        return await super().kill_by_id(
            api_key=api_key, sandbox_id=sandbox_id, proxy=proxy, options=opts,
        )

    async def get_info(
        self,
        *,
        api_key: str,
        sandbox_id: str,
        proxy: str = "",
        timeout: int = 20,
        options: dict | None = None,
    ) -> CloudSandboxInfo | None:
        opts = self.resolve_options(options)
        info = await super().get_info(
            api_key=api_key, sandbox_id=sandbox_id, proxy=proxy, timeout=timeout, options=opts,
        )
        if info is not None:
            info.provider_id = self.provider_id
        return info

    async def list_instances(
        self,
        *,
        api_key: str,
        proxy: str = "",
        metadata: dict | None = None,
        options: dict | None = None,
    ) -> tuple[list[CloudSandboxInfo], bool]:
        opts = self.resolve_options(options)
        items, complete = await super().list_instances(
            api_key=api_key, proxy=proxy, metadata=metadata, options=opts,
        )
        for item in items:
            item.provider_id = self.provider_id
        return items, complete

    async def test_connection(
        self, *, api_key: str, proxy: str = "", options: dict | None = None,
    ) -> dict:
        if not self.is_available():
            return {"ok": False, "provider_id": self.provider_id, "error": "SDK 未安装"}
        opts = self.resolve_options(options)
        caps = self.capabilities_for(opts)
        started = time.monotonic()
        if caps.inventory_list:
            instances, complete = await self.list_instances(
                api_key=api_key, proxy=proxy, options=opts,
            )
            latency_ms = round((time.monotonic() - started) * 1000.0, 1)
            return {
                "ok": True,
                "provider_id": self.provider_id,
                "latency_ms": latency_ms,
                "running_count": sum(1 for item in instances if item.state == "running"),
                "paused_count": sum(1 for item in instances if item.state == "paused"),
                "saved_count": len(instances) if complete else None,
            }
        return {"ok": True, "provider_id": self.provider_id, "latency_ms": 0.0}
