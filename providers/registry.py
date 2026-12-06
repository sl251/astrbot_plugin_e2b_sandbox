"""沙箱 Provider 注册中心与只读社区 Entry Points 发现。"""

from importlib import metadata

from .base import SandboxProvider


class ProviderRegistry:
    """管理已注册的内置/兼容/已审核扩展 Provider 实例。"""

    def __init__(self):
        self._providers: dict[str, SandboxProvider] = {}

    def register(self, provider: SandboxProvider) -> SandboxProvider:
        provider_id = str(getattr(provider, "provider_id", "") or "").strip()
        if not provider_id:
            raise ValueError("Provider must define a non-empty provider_id.")
        self._providers[provider_id] = provider
        return provider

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

    @staticmethod
    def discover_entry_points(group: str = "astrbot_sandbox.providers") -> list[dict]:
        """仅读取已安装包的 Entry Points 元数据，绝不自动加载或执行第三方模块代码。"""
        discovered = []
        try:
            eps = metadata.entry_points(group=group)
        except TypeError:
            all_eps = metadata.entry_points()
            eps = all_eps.get(group, ()) if isinstance(all_eps, dict) else ()
        except Exception:
            return []

        for ep in eps:
            dist = getattr(ep, "dist", None)
            discovered.append({
                "name": str(getattr(ep, "name", "") or ""),
                "value": str(getattr(ep, "value", "") or ""),
                "package": str(getattr(dist, "name", "") or ""),
                "version": str(getattr(dist, "version", "") or ""),
                "approved": False,
            })
        return discovered
