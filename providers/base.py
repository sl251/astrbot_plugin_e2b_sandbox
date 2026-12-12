"""多云沙箱 Provider 统一抽象接口、能力声明与标准数据结构。"""

from abc import ABC, abstractmethod
from dataclasses import dataclass, field
from enum import Enum
from typing import Any

from ..constants import DEFAULT_UPLOAD_DIR, DEFAULT_WORK_DIR


class ProviderErrorKind(str, Enum):
    """跨供应商统一错误语义分类，供调度、冷却与重试决策使用。"""

    AUTH = "auth"
    QUOTA_EXHAUSTED = "quota_exhausted"
    RATE_LIMITED = "rate_limited"
    NOT_FOUND = "not_found"
    BAD_REQUEST = "bad_request"
    TIMEOUT = "timeout"
    NETWORK = "network"
    UNSUPPORTED = "unsupported"
    UNKNOWN = "unknown"


class PauseMode(str, Enum):
    """沙箱休眠/暂停时的状态保留语义。"""

    NONE = "none"
    DISK_ONLY = "disk_only"
    MEMORY_AND_DISK = "memory_and_disk"


@dataclass(frozen=True)
class CapabilityFlags:
    """声明单个供应商实例支持的可选能力边界。"""

    native_code_interpreter: bool = False
    pause_mode: PauseMode = PauseMode.NONE
    reconnect: bool = False
    extend_timeout: bool = False
    inventory_list: bool = False
    metadata_filter: bool = False
    quota_query: bool = False
    custom_template: bool = False


@dataclass
class CloudSandboxInfo:
    """云端沙箱实例只读元数据快照。"""

    sandbox_id: str
    state: str
    metadata: dict = field(default_factory=dict)
    end_at: Any = None
    provider_id: str = "e2b"


@dataclass
class ExecutionResult:
    """跨后端统一的 Python 代码执行输出信封。"""

    stdout: str = ""
    stderr: str = ""
    text: str = ""
    results: list = field(default_factory=list)
    error: Any = None
    raw: Any = None
    variables_reset: bool = False


class SandboxHandle(ABC):
    """已激活沙箱实例的统一操作句柄。"""

    sandbox_id: str
    provider_id: str
    work_dir: str
    upload_dir: str
    capabilities: CapabilityFlags

    @abstractmethod
    async def run_command(self, command: str, timeout: int = 60) -> Any:
        """在沙箱内执行单条 Shell 命令并返回含 stdout/stderr/exit_code 的对象。"""

    async def run_python_native(
        self,
        code: str,
        *,
        timeout: int,
        on_stdout=None,
        on_stderr=None,
        on_result=None,
    ) -> Any:
        """使用后端原生 Python 解释器执行代码（仅 native_code_interpreter=True 时可用）。"""
        raise NotImplementedError("This sandbox handle does not support native Python interpreter.")

    @abstractmethod
    async def read_bytes(self, remote_path: str, timeout: int = 30) -> bytes:
        """从沙箱读取二进制文件字节流。"""

    @abstractmethod
    async def write_bytes(self, remote_path: str, content: bytes) -> None:
        """向沙箱指定路径写入二进制或文本内容。"""

    async def pause(self) -> Any:
        """暂停或休眠当前沙箱实例（不支持暂停的后端保持默认 NotImplementedError）。"""
        raise NotImplementedError("This sandbox provider does not support pausing.")

    async def set_timeout(self, seconds: int) -> bool:
        """更新运行中沙箱的存活超时时间；成功更新返回 True，不支持返回 False。"""
        return False


class SandboxProvider(ABC):
    """云沙箱供应商适配器基类（面向生命周期、对账、额度查询与错误分类）。"""

    provider_id: str = ""
    display_name: str = ""
    api_version: str = "1"
    work_dir: str = DEFAULT_WORK_DIR
    upload_dir: str = DEFAULT_UPLOAD_DIR
    min_create_interval_seconds: float = 0.0
    free_tier_summary: str = ""
    automatic_standby: bool = False  # 允许在云端无法区分运行和待机时返回本地 idle
    default_lane: str = "one_time_credit"
    config_schema: tuple[dict, ...] = ()

    @property
    @abstractmethod
    def capabilities(self) -> CapabilityFlags:
        """返回当前运行时环境下该供应商支持的能力声明。"""

    def is_available(self) -> bool:
        """返回运行该供应商所需的本地 SDK / 依赖是否已就绪。"""
        return True

    def normalize_metadata(self, metadata: dict | None) -> dict[str, str]:
        """将内部审计元数据规范化为当前供应商可接受的键值格式（供建机与 CloudCheck 统一使用）。"""
        if not metadata:
            return {}
        return {
            str(k): str("" if v is None else v)
            for k, v in metadata.items()
            if k is not None and str(k) != ""
        }

    @abstractmethod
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
        """在云端创建新沙箱并返回统一操作句柄。"""

    @abstractmethod
    async def connect(
        self,
        *,
        api_key: str,
        sandbox_id: str,
        timeout: int,
        proxy: str = "",
        options: dict | None = None,
    ) -> SandboxHandle:
        """重连或唤醒已有沙箱并返回统一操作句柄。"""

    @abstractmethod
    async def pause_by_id(
        self,
        *,
        api_key: str,
        sandbox_id: str,
        proxy: str = "",
        options: dict | None = None,
    ) -> Any:
        """按 ID 暂停沙箱。自动待机后端可返回 {"state": "idle"} 表示仅释放本地名额。"""

    @abstractmethod
    async def kill_by_id(
        self,
        *,
        api_key: str,
        sandbox_id: str,
        proxy: str = "",
        options: dict | None = None,
    ) -> Any:
        """按沙箱 ID 销毁云端沙箱。"""

    @abstractmethod
    async def get_info(
        self,
        *,
        api_key: str,
        sandbox_id: str,
        proxy: str = "",
        timeout: int = 20,
        options: dict | None = None,
    ) -> CloudSandboxInfo | None:
        """查询单个云端沙箱状态；若云端确认已不存在（404）返回 None。"""

    @abstractmethod
    async def list_instances(
        self,
        *,
        api_key: str,
        proxy: str = "",
        metadata: dict | None = None,
        options: dict | None = None,
    ) -> tuple[list[CloudSandboxInfo], bool]:
        """列举云端运行中/暂停中的实例，返回 (实例列表, 是否完整无截断)。"""

    async def test_connection(
        self, *, api_key: str, proxy: str = "", options: dict | None = None,
    ) -> dict:
        """可选连通性探测，供管理面板或调度前验证凭据可用性。"""
        return {"ok": self.is_available(), "provider_id": self.provider_id}

    async def query_quota(
        self, *, api_key: str, proxy: str = "", options: dict | None = None,
    ) -> dict | None:
        """可选官方额度/并发查询接口；不支持官方查询时返回 None。"""
        return None

    def api_error_status(self, exc: BaseException) -> int | None:
        """从异常对象提取 HTTP/RPC 状态码（若无则返回 None）。"""
        return getattr(exc, "status_code", None)

    @abstractmethod
    def classify_error(self, exc: BaseException) -> ProviderErrorKind:
        """将供应商专属异常归一化为标准 ProviderErrorKind。"""

    def is_not_found(self, exc: BaseException) -> bool:
        """判断异常是否代表目标沙箱在云端已不存在。"""
        return self.classify_error(exc) == ProviderErrorKind.NOT_FOUND

    def is_account_rejection(self, exc: BaseException) -> bool:
        """判断异常是否属于账户/凭据级拒绝（鉴权、欠费、限流）。"""
        return self.classify_error(exc) in (
            ProviderErrorKind.AUTH,
            ProviderErrorKind.QUOTA_EXHAUSTED,
            ProviderErrorKind.RATE_LIMITED,
        )

    def is_activation_rejected(self, exc: BaseException) -> bool:
        """判断异常是否属于明确未触发唤醒或未激活成功的请求拒绝。"""
        return bool(getattr(exc, "activation_rejected", False)) or self.classify_error(exc) in (
            ProviderErrorKind.BAD_REQUEST,
            ProviderErrorKind.AUTH,
            ProviderErrorKind.QUOTA_EXHAUSTED,
            ProviderErrorKind.NOT_FOUND,
            ProviderErrorKind.RATE_LIMITED,
        )
