# 开放沙箱 Provider 扩展开发指南

本插件自多 Provider 架构升级起，开放标准 `astrbot_sandbox.providers` Entry Points 扩展机制。外部 Python 包无需修改插件核心源码，即可接入自建容器平台、企业私有沙箱网关或其它云服务商。

---

## 一、核心安全与兼容约束

1. **显式审核机制（默认不自动加载）**：
   - 宿主启动与常规扫描仅通过 `importlib.metadata.entry_points` 读取已安装包的名称、模块路径与版本元数据，**绝不自动 `import` 或执行任何未授权模块代码**。
   - 只有管理员在控制台 **供应商 → 扩展** 中显式审核并开启对应扩展后，`ProviderRegistry.sync_approved_extensions()` 才会加载其实例；关闭时自动从内存注册表卸载。
2. **协议与命名隔离**：
   - `api_version` 必须为 `"1"`；
   - 返回对象必须是 `SandboxProvider` 子类实例（建议直接继承插件暴露的 `SandboxProvider` 与 `SandboxHandle`）；
   - 不得使用内置保留 `provider_id`（`e2b`、`freestyle`、`e2b_compatible`、`blaxel`）。
3. **SSRF 与密钥隔离规范**：
   - 若扩展接收管理员输入的自定义网关 `base_url` / `endpoint`，须遵循 SSRF 校验（公网 HTTPS 优先，私网地址需显式 `allow_private_endpoint=True` 才放行）；
   - 日志、报错及状态输出中禁止打印 `api_key` 明文。

---

## 二、实现自定义 Provider 示例

```python
from sandbox_plugin.providers import (
    CapabilityFlags,
    CloudSandboxInfo,
    PauseMode,
    ProviderErrorKind,
    SandboxHandle,
    SandboxProvider,
)


class MyCustomHandle(SandboxHandle):
    async def run_command(self, command: str, timeout: int = 60):
        # 返回包含 stdout / stderr / exit_code 属性的对象
        ...

    async def read_bytes(self, remote_path: str, timeout: int = 30) -> bytes:
        ...

    async def write_bytes(self, remote_path: str, content: bytes) -> None:
        ...


class MyCustomProvider(SandboxProvider):
    provider_id = "my_custom"
    display_name = "My Custom Sandbox"
    api_version = "1"
    work_dir = "/workspace"
    upload_dir = "/workspace/uploads"
    free_tier_summary = "自建零边际成本节点"
    default_lane = "self_hosted"
    config_schema = (
        {"name": "base_url", "label": "服务端地址", "type": "string", "placeholder": "https://sandbox.example.com"},
        {"name": "allow_private_endpoint", "label": "允许私网端点", "type": "bool", "default": False},
    )

    @property
    def capabilities(self) -> CapabilityFlags:
        return CapabilityFlags(
            native_code_interpreter=False,  # 设为 False 将自动使用 ManagedPythonWorker 保持跨轮 Python 变量
            pause_mode=PauseMode.NONE,      # 不支持暂停时填 NONE，系统将自动在空闲/结束时安全回收销毁
            reconnect=True,
            extend_timeout=False,
            inventory_list=True,
            metadata_filter=False,
            quota_query=False,
            custom_template=True,
        )

    def classify_error(self, exc: BaseException) -> ProviderErrorKind:
        ...

    async def create(self, *, api_key: str, timeout: int, proxy: str = "", template: str = "", metadata=None, on_start=None, check_available=None, options=None) -> MyCustomHandle:
        ...

    async def connect(self, *, api_key: str, sandbox_id: str, timeout: int, proxy: str = "", options=None) -> MyCustomHandle:
        ...

    async def pause_by_id(self, *, api_key: str, sandbox_id: str, proxy: str = "", options=None):
        raise NotImplementedError

    async def kill_by_id(self, *, api_key: str, sandbox_id: str, proxy: str = "", options=None):
        ...

    async def get_info(self, *, api_key: str, sandbox_id: str, proxy: str = "", timeout: int = 20, options=None) -> CloudSandboxInfo | None:
        ...

    async def list_instances(self, *, api_key: str, proxy: str = "", metadata=None, options=None) -> tuple[list[CloudSandboxInfo], bool]:
        ...
```

> 若扩展运行环境无原生 Jupyter 内核（`native_code_interpreter=False`），控制面会自动为您接入 `ManagedPythonWorker`，只需正确实现 `run_command`、`read_bytes` 和 `write_bytes`，即可零改动获得跨轮内存变量、绘图回传（`display()`）和 `SIGALRM`/强杀超时恢复能力。

---

## 三、注册 `pyproject.toml` Entry Point

在第三方扩展包的 `pyproject.toml` 中声明：

```toml
[project.entry-points."astrbot_sandbox.providers"]
my_custom = "my_sandbox_provider:MyCustomProvider"
```

安装该包并重启 AstrBot 后，在插件 WebUI **供应商 → 社区扩展** 中即可看到未加载的候选扩展元数据；勾选审核启用即可生效。

---

## 四、扩展契约验收检查清单

建议在扩展包仓库中参考本仓库 [test_provider_contract.py](file:///d:/文件仓库/gemini%20work/astrbot_plugin_e2b_sandbox_multi_provider/tests/test_provider_contract.py) 与 [test_providers_extended.py](file:///d:/文件仓库/gemini%20work/astrbot_plugin_e2b_sandbox_multi_provider/tests/test_providers_extended.py) 验证以下项目：

1. `isinstance(provider, SandboxProvider)` 与 `api_version == "1"`；
2. `create` → `write_bytes` / `read_bytes` → `run_command` → `get_info` → `kill_by_id` 全闭环；
3. `kill_by_id` 后 `get_info` 返回 `None`；
4. `classify_error` 对 401/403（`AUTH`）、402（`QUOTA_EXHAUSTED`）、404（`NOT_FOUND`）、429（`RATE_LIMITED`）、超时（`TIMEOUT`）分类准确；
5. 自定义内网地址默认拒绝（开启 `allow_private_endpoint=True` 后方放行）。
