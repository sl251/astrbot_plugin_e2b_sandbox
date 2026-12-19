"""沙箱 Provider 注册中心、描述元数据汇总与显式审核社区 Entry Points 加载机制。"""

from dataclasses import dataclass, field
from importlib import metadata
from typing import Any

from .base import CapabilityFlags, SandboxProvider

BUILTIN_PROVIDER_IDS = frozenset({"e2b", "freestyle", "e2b_compatible", "blaxel"})
REQUIRED_PROVIDER_API_VERSION = "1"


@dataclass
class ProviderDescriptor:
    """面向调度器与 WebUI 的供应商只读描述对象。"""

    provider_id: str
    display_name: str
    api_version: str
    builtin: bool
    available: bool
    enabled: bool
    work_dir: str
    upload_dir: str
    free_tier_summary: str
    default_lane: str
    capabilities: CapabilityFlags
    config_schema: list[dict[str, Any]] = field(default_factory=list)

    def to_dict(self) -> dict[str, Any]:
        caps = self.capabilities
        return {
            "provider_id": self.provider_id,
            "display_name": self.display_name,
            "api_version": self.api_version,
            "builtin": self.builtin,
            "available": self.available,
            "enabled": self.enabled,
            "work_dir": self.work_dir,
            "upload_dir": self.upload_dir,
            "free_tier_summary": self.free_tier_summary,
            "default_lane": self.default_lane,
            "capabilities": {
                "native_code_interpreter": caps.native_code_interpreter,
                "pause_mode": caps.pause_mode.value,
                "reconnect": caps.reconnect,
                "extend_timeout": caps.extend_timeout,
                "inventory_list": caps.inventory_list,
                "metadata_filter": caps.metadata_filter,
                "quota_query": caps.quota_query,
                "custom_template": caps.custom_template,
            },
            "config_schema": list(self.config_schema),
        }


class ProviderRegistry:
    """管理已注册的内置/兼容/已审核扩展 Provider 实例。"""

    def __init__(self):
        self._providers: dict[str, SandboxProvider] = {}
        self._extension_errors: dict[str, str] = {}
        self._loaded_extensions: dict[str, str] = {}  # ep_name -> provider_id

    def register(self, provider: SandboxProvider) -> SandboxProvider:
        provider_id = str(getattr(provider, "provider_id", "") or "").strip()
        if not provider_id:
            raise ValueError("Provider must define a non-empty provider_id.")
        self._providers[provider_id] = provider
        return provider

    def unregister(self, provider_id: str) -> None:
        """卸载非内置扩展 Provider（禁止卸载内置适配器）。"""
        key = str(provider_id or "").strip()
        if key in BUILTIN_PROVIDER_IDS:
            raise ValueError(f"Cannot unregister built-in provider '{key}'.")
        self._providers.pop(key, None)

    def get(self, provider_id: str) -> SandboxProvider | None:
        return self._providers.get(str(provider_id or "").strip())

    def require(self, provider_id: str) -> SandboxProvider:
        key = str(provider_id or "").strip()
        provider = self._providers.get(key)
        if provider is None:
            raise RuntimeError(f"Sandbox provider '{key}' is not registered.")
        return provider

    def list_providers(self) -> list[SandboxProvider]:
        return list(self._providers.values())

    def describe_providers(self, enabled_map: dict[str, bool] | None = None) -> list[dict[str, Any]]:
        states = enabled_map or {}
        items = []
        for provider in self._providers.values():
            pid = provider.provider_id
            desc = ProviderDescriptor(
                provider_id=pid,
                display_name=getattr(provider, "display_name", "") or pid,
                api_version=str(getattr(provider, "api_version", "1") or "1"),
                builtin=pid in BUILTIN_PROVIDER_IDS,
                available=bool(provider.is_available()),
                enabled=bool(states.get(pid, True)),
                work_dir=provider.work_dir,
                upload_dir=provider.upload_dir,
                free_tier_summary=str(getattr(provider, "free_tier_summary", "") or ""),
                default_lane=str(getattr(provider, "default_lane", "one_time_credit") or "one_time_credit"),
                capabilities=provider.capabilities,
                config_schema=list(getattr(provider, "config_schema", ()) or ()),
            )
            items.append(desc.to_dict())
        return items

    @staticmethod
    def _iter_entry_points(group: str):
        try:
            return tuple(metadata.entry_points(group=group))
        except TypeError:
            all_eps = metadata.entry_points()
            return tuple(all_eps.get(group, ()) if isinstance(all_eps, dict) else ())
        except Exception:
            return ()

    @classmethod
    def _is_approved_entry_point(cls, pkg_name: str, ep_name: str, approved: set[str]) -> bool:
        """兼容按 'package:entry_point'（推荐，防重名越权）及旧版纯 'entry_point' 匹配审批。"""
        if not ep_name:
            return False
        return (bool(pkg_name) and f"{pkg_name}:{ep_name}" in approved) or (ep_name in approved)

    @classmethod
    def _entry_point_key(cls, pkg_name: str, ep_name: str) -> str:
        return f"{pkg_name}:{ep_name}" if pkg_name else ep_name

    @classmethod
    def discover_entry_points(
        cls,
        group: str = "astrbot_sandbox.providers",
        *,
        approved_names: set[str] | frozenset[str] | None = None,
        loaded_map: dict[str, str] | None = None,
        errors_map: dict[str, str] | None = None,
    ) -> list[dict]:
        """仅读取已安装包的 Entry Points 元数据，绝不自动加载或执行第三方模块代码。"""
        approved = {str(item or "").strip() for item in (approved_names or ()) if str(item or "").strip()}
        loaded = loaded_map or {}
        errors = errors_map or {}
        discovered = []
        for ep in cls._iter_entry_points(group):
            ep_name = str(getattr(ep, "name", "") or "")
            dist = getattr(ep, "dist", None)
            pkg_name = str(getattr(dist, "name", "") or "")
            full_key = cls._entry_point_key(pkg_name, ep_name)
            pid = loaded.get(full_key) or loaded.get(ep_name, "")
            err = errors.get(full_key) or errors.get(ep_name, "")
            discovered.append({
                "name": ep_name,
                "entry_point": ep_name,
                "value": str(getattr(ep, "value", "") or ""),
                "package": pkg_name,
                "version": str(getattr(dist, "version", "") or ""),
                "approved": cls._is_approved_entry_point(pkg_name, ep_name, approved),
                "loaded": bool(pid),
                "provider_id": pid,
                "error": err,
            })
        return discovered

    def list_extensions(
        self,
        approved_names: set[str] | frozenset[str] | None = None,
        group: str = "astrbot_sandbox.providers",
    ) -> list[dict]:
        """返回带审核、加载状态与错误摘要的社区扩展清单。"""
        return self.discover_entry_points(
            group=group,
            approved_names=approved_names,
            loaded_map=self._loaded_extensions,
            errors_map=self._extension_errors,
        )

    def sync_approved_extensions(
        self,
        approved_names: set[str] | frozenset[str] | None = None,
        group: str = "astrbot_sandbox.providers",
    ) -> dict[str, list[str]]:
        """按管理员显式审核列表加载或卸载第三方 Entry Point 扩展，单插件异常隔离不影响主系统。"""
        approved = {str(name or "").strip() for name in (approved_names or ()) if str(name or "").strip()}
        loaded_now: list[str] = []
        unloaded_now: list[str] = []
        failed_now: list[str] = []

        # 先卸载不再处于审核列表中的已加载扩展
        for ext_key, pid in list(self._loaded_extensions.items()):
            pkg_part, _, name_part = ext_key.partition(":")
            still_approved = ext_key in approved or (not name_part and ext_key in approved) or (
                bool(name_part) and self._is_approved_entry_point(pkg_part, name_part, approved)
            )
            if not still_approved:
                if pid not in BUILTIN_PROVIDER_IDS:
                    self._providers.pop(pid, None)
                self._loaded_extensions.pop(ext_key, None)
                unloaded_now.append(ext_key)

        self._extension_errors = {
            k: v
            for k, v in self._extension_errors.items()
            if k in approved or (":" in k and self._is_approved_entry_point(*k.split(":", 1), approved))
        }

        if not approved:
            return {"loaded": loaded_now, "unloaded": unloaded_now, "failed": failed_now}

        for ep in self._iter_entry_points(group):
            ep_name = str(getattr(ep, "name", "") or "")
            dist = getattr(ep, "dist", None)
            pkg_name = str(getattr(dist, "name", "") or "")
            ext_key = self._entry_point_key(pkg_name, ep_name)
            if not self._is_approved_entry_point(pkg_name, ep_name, approved):
                continue
            if ext_key in self._loaded_extensions or ep_name in self._loaded_extensions:
                continue
            try:
                target = ep.load()
                instance = target() if callable(target) and not isinstance(target, SandboxProvider) else target
                if not isinstance(instance, SandboxProvider):
                    raise TypeError("Extension must return a SandboxProvider instance.")
                api_ver = str(getattr(instance, "api_version", "") or "").strip()
                if api_ver != REQUIRED_PROVIDER_API_VERSION:
                    raise ValueError(
                        f"Incompatible provider api_version={api_ver!r}; expected {REQUIRED_PROVIDER_API_VERSION!r}."
                    )
                pid = str(getattr(instance, "provider_id", "") or "").strip()
                if not pid:
                    raise ValueError("Extension provider_id must be non-empty.")
                if pid in BUILTIN_PROVIDER_IDS:
                    raise ValueError(f"Extension cannot override built-in provider '{pid}'.")
                if pid in self._providers:
                    raise ValueError(f"Duplicate provider_id '{pid}'.")
                self.register(instance)
                self._loaded_extensions[ext_key] = pid
                self._extension_errors.pop(ext_key, None)
                self._extension_errors.pop(ep_name, None)
                loaded_now.append(ext_key)
            except Exception as exc:
                self._extension_errors[ext_key] = f"{type(exc).__name__}: {exc}"
                failed_now.append(ext_key)

        return {"loaded": loaded_now, "unloaded": unloaded_now, "failed": failed_now}
