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
from .e2b import E2BProvider, E2BSandboxHandle, ensure_sandbox_handle
from .freestyle import FreestyleAPIError, FreestyleProvider, FreestyleSandboxHandle
from .registry import ProviderRegistry

__all__ = [
    "CapabilityFlags",
    "CloudSandboxInfo",
    "E2BProvider",
    "E2BSandboxHandle",
    "ExecutionResult",
    "FreestyleAPIError",
    "FreestyleProvider",
    "FreestyleSandboxHandle",
    "PauseMode",
    "ProviderErrorKind",
    "ProviderRegistry",
    "SandboxHandle",
    "SandboxProvider",
    "ensure_sandbox_handle",
]
