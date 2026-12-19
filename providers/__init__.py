"""多云沙箱 Provider 抽象层与内置适配器集合。"""

from .base import (
    CapabilityFlags,
    CloudSandboxInfo,
    ExecutionResult,
    PauseMode,
    ProviderErrorKind,
    SandboxHandle,
    SandboxProvider,
)
from .blaxel import BlaxelAPIError, BlaxelProvider, BlaxelSandboxHandle
from .e2b import E2BProvider, E2BSandboxHandle, ensure_sandbox_handle
from .e2b_compatible import COMPATIBLE_PRESETS, E2BCompatibleProvider
from .freestyle import FreestyleAPIError, FreestyleProvider, FreestyleSandboxHandle
from .registry import BUILTIN_PROVIDER_IDS, ProviderDescriptor, ProviderRegistry

__all__ = [
    "BUILTIN_PROVIDER_IDS",
    "BlaxelAPIError",
    "BlaxelProvider",
    "BlaxelSandboxHandle",
    "COMPATIBLE_PRESETS",
    "CapabilityFlags",
    "CloudSandboxInfo",
    "E2BCompatibleProvider",
    "E2BProvider",
    "E2BSandboxHandle",
    "ExecutionResult",
    "FreestyleAPIError",
    "FreestyleProvider",
    "FreestyleSandboxHandle",
    "PauseMode",
    "ProviderDescriptor",
    "ProviderErrorKind",
    "ProviderRegistry",
    "SandboxHandle",
    "SandboxProvider",
    "ensure_sandbox_handle",
]
