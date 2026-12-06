"""Phase 0 多云 Provider 抽象层契约测试、非 E2B 解耦集成与向后兼容测试。"""

import asyncio
import importlib
import json
import sys
import types
import unittest
from pathlib import Path
from unittest.mock import AsyncMock, patch

from helpers import Event, FakeSDK, Query, State, TestDirectory, load_main


main = load_main()
providers_pkg = importlib.import_module(f"{main.__package__}.providers")
CapabilityFlags = providers_pkg.CapabilityFlags
CloudSandboxInfo = providers_pkg.CloudSandboxInfo
E2BProvider = providers_pkg.E2BProvider
E2BSandboxHandle = providers_pkg.E2BSandboxHandle
PauseMode = providers_pkg.PauseMode
ProviderErrorKind = providers_pkg.ProviderErrorKind
ProviderRegistry = providers_pkg.ProviderRegistry
SandboxHandle = providers_pkg.SandboxHandle
SandboxProvider = providers_pkg.SandboxProvider


class MockCloudHandle(SandboxHandle):
    """用于验证非 E2B 工作目录与执行路径解耦的模拟沙箱句柄。"""

    def __init__(self, sandbox_id: str, work_dir: str = "/workspace", upload_dir: str = "/workspace/uploads"):
        self.sandbox_id = sandbox_id
        self.provider_id = "mock_cloud"
        self.work_dir = work_dir
        self.upload_dir = upload_dir
        self.capabilities = CapabilityFlags(
            native_code_interpreter=True,
            pause_mode=PauseMode.DISK_ONLY,
            reconnect=True,
            extend_timeout=False,
            inventory_list=False,
            metadata_filter=False,
            quota_query=False,
            custom_template=False,
        )
        self.commands_called = []
        self.files = {}
        self.paused = False

    async def run_command(self, command: str, timeout: int = 60):
        self.commands_called.append(command)
        if command.startswith("find "):
            lines = [f"{path}\t{len(data)}\t1700000000.0" for path, data in self.files.items()]
            return types.SimpleNamespace(exit_code=0, stdout="\n".join(lines), stderr="")
        if command.startswith("stat -c %s "):
            target = command.split("stat -c %s ", 1)[1].strip("'\"")
            data = self.files.get(target)
            if data is None:
                return types.SimpleNamespace(exit_code=1, stdout="", stderr="not found")
            return types.SimpleNamespace(exit_code=0, stdout=str(len(data)), stderr="")
        return types.SimpleNamespace(exit_code=0, stdout="", stderr="")

    async def run_python_native(self, code: str, *, timeout: int, on_stdout=None, on_stderr=None, on_result=None):
        if on_stdout:
            on_stdout("ok")
        return types.SimpleNamespace(results=[], text="", error=None)

    async def read_bytes(self, remote_path: str, timeout: int = 30) -> bytes:
        return self.files[remote_path]

    async def write_bytes(self, remote_path: str, content: bytes) -> None:
        self.files[remote_path] = content

    async def pause(self):
        self.paused = True

    async def set_timeout(self, seconds: int):
        return None


class MockCloudProvider(SandboxProvider):
    """自定义非 E2B 供应商桩实现（带自定义工作目录、DISK_ONLY 与关闭列表核对）。"""

    provider_id = "mock_cloud"
    display_name = "Mock Cloud"
    work_dir = "/workspace"
    upload_dir = "/workspace/uploads"
    min_create_interval_seconds = 0.0

    def __init__(self):
        self.handles = {}
        self.killed = []

    @property
    def capabilities(self) -> CapabilityFlags:
        return CapabilityFlags(
            native_code_interpreter=True,
            pause_mode=PauseMode.DISK_ONLY,
            reconnect=True,
            extend_timeout=False,
            inventory_list=False,
            metadata_filter=False,
            quota_query=False,
            custom_template=False,
        )

    async def create(self, *, api_key: str, timeout: int, proxy: str = "", template: str = "", metadata=None, on_start=None, check_available=None):
        if on_start:
            on_start()
        handle = MockCloudHandle("mc-001", work_dir=self.work_dir, upload_dir=self.upload_dir)
        self.handles[handle.sandbox_id] = handle
        return handle

    async def connect(self, *, api_key: str, sandbox_id: str, timeout: int, proxy: str = ""):
        return self.handles[sandbox_id]

    async def pause_by_id(self, *, api_key: str, sandbox_id: str, proxy: str = ""):
        self.handles[sandbox_id].paused = True

    async def kill_by_id(self, *, api_key: str, sandbox_id: str, proxy: str = ""):
        self.killed.append(sandbox_id)
        self.handles.pop(sandbox_id, None)

    async def get_info(self, *, api_key: str, sandbox_id: str, proxy: str = "", timeout: int = 20):
        handle = self.handles.get(sandbox_id)
        if not handle:
            return None
        return CloudSandboxInfo(
            sandbox_id=sandbox_id,
            state="paused" if handle.paused else "running",
            provider_id=self.provider_id,
        )

    async def list_instances(self, *, api_key: str, proxy: str = "", metadata=None):
        return [], True

    def classify_error(self, exc: BaseException) -> ProviderErrorKind:
        if getattr(exc, "status_code", None) == 404:
            return ProviderErrorKind.NOT_FOUND
        return ProviderErrorKind.UNKNOWN


class ProviderContractTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        FakeSDK.reset()
        self.tempdir = TestDirectory()
        self.patches = [
            patch.object(main, "get_astrbot_data_path", lambda: self.tempdir.name),
            patch.object(main, "AsyncSandbox", FakeSDK),
            patch.object(main, "SandboxQuery", Query),
            patch.object(main, "SandboxState", State),
        ]
        for p in self.patches:
            p.start()
        self.context = types.SimpleNamespace(add_llm_tools=lambda *tools: None)
        self.plugin = main.Main(self.context, {
            "e2b_api_keys": ["e2b_key_1 # 主力"],
            "enable_user_whitelist": False,
        })

    async def asyncTearDown(self):
        await self.plugin.terminate()
        for p in self.patches:
            p.stop()
        self.tempdir.cleanup()

    def test_registry_and_readonly_entry_point_discovery(self):
        registry = ProviderRegistry()
        mock_prov = MockCloudProvider()
        registry.register(mock_prov)
        self.assertIs(registry.get("mock_cloud"), mock_prov)
        with self.assertRaises(RuntimeError):
            registry.require("missing_provider")

        fake_ep = types.SimpleNamespace(
            name="demo",
            value="demo_pkg.provider:DemoProvider",
            dist=types.SimpleNamespace(name="demo-pkg", version="0.1.0"),
        )
        with patch.object(
            sys.modules[ProviderRegistry.__module__].metadata,
            "entry_points",
            return_value=[fake_ep],
        ):
            found = ProviderRegistry.discover_entry_points()
        self.assertEqual(len(found), 1)
        self.assertEqual(found[0]["package"], "demo-pkg")
        self.assertFalse(found[0]["approved"])

    def test_e2b_provider_error_classification_and_capabilities(self):
        provider = self.plugin._get_provider("e2b")
        self.assertTrue(provider.is_available())
        self.assertTrue(provider.capabilities.native_code_interpreter)
        self.assertEqual(provider.capabilities.pause_mode, PauseMode.MEMORY_AND_DISK)
        self.assertTrue(provider.capabilities.inventory_list)

        err_402 = RuntimeError("402: Payment required")
        self.assertEqual(provider.classify_error(err_402), ProviderErrorKind.QUOTA_EXHAUSTED)
        self.assertTrue(provider.is_account_rejection(err_402))

        err_404 = RuntimeError("404: Sandbox not found")
        self.assertEqual(provider.classify_error(err_404), ProviderErrorKind.NOT_FOUND)
        self.assertTrue(provider.is_not_found(err_404))

    async def test_non_e2b_provider_workdir_media_and_cloud_check_degrade(self):
        mock_prov = MockCloudProvider()
        self.plugin._providers.register(mock_prov)

        event = Event("u1")
        session_id = self.plugin._get_session_id(event)
        handle = MockCloudHandle("mc-001", work_dir="/workspace", upload_dir="/workspace/uploads")
        mock_prov.handles["mc-001"] = handle

        self.plugin._update_sandbox_session(
            session_id,
            "mc-001",
            status="running",
            key_id=self.plugin._key_pool._order[0],
            provider_id="mock_cloud",
            work_dir="/workspace",
            upload_dir="/workspace/uploads",
        )
        self.assertEqual(self.plugin._session_work_dirs(session_id), ("/workspace", "/workspace/uploads"))

        # 验证附件上传至非 E2B 自定义上传目录 /workspace/uploads
        local_src = Path(self.tempdir.name) / "sample.csv"
        local_src.write_text("a,b\n1,2\n", encoding="utf-8")
        uploaded = await self.plugin._stage_pending_files(
            event,
            handle,
            [{"name": "sample.csv", "path": str(local_src), "_trusted_hydrated": True}],
        )
        self.assertEqual(uploaded, ["/workspace/uploads/sample.csv"])
        self.assertIn("/workspace/uploads/sample.csv", handle.files)

        # 验证产物采集与文本路径解析支持 /workspace 前缀
        before = await self.plugin._snapshot_sandbox_files(handle)
        handle.files["/workspace/out/report.txt"] = b"hello report"
        collected = await self.plugin._collect_generated_files(
            handle,
            [{"name": "sample.csv"}],
            ["Saved to /workspace/out/report.txt"],
            session_id,
            before,
        )
        self.assertEqual(len(collected), 1)
        self.assertEqual(collected[0][0], "report.txt")
        self.assertEqual(collected[0][2], "/workspace/out/report.txt")

        # 验证 CloudCheck 遇到不支持 inventory_list 的 Provider 时安全标记而非崩溃
        findings, _, _, _ = await self.plugin._web_panel._cloud.scan()
        self.assertTrue(
            any(f[0] == "unverified" and f[1] == session_id and f[4] == "provider_unsupported" for f in findings)
        )

    def test_legacy_session_defaults_to_e2b_provider_and_diag_contains_providers(self):
        self.plugin._sandbox_state_path.write_text(
            json.dumps({
                "test:friend:legacy": {
                    "sandbox_id": "sbx-legacy",
                    "status": "paused",
                    "last_active": 1000.0,
                    "paused_at": 1000.0,
                    "key_id": self.plugin._key_pool._order[0],
                }
            }),
            encoding="utf-8",
        )
        self.plugin._load_sandbox_sessions()
        meta = self.plugin.sandbox_sessions["test:friend:legacy"]
        self.assertEqual(self.plugin._session_provider_id(meta), "e2b")
        diag = self.plugin._web_panel._diagnostics()
        self.assertTrue(any(p["provider_id"] == "e2b" for p in diag["runtime"]["providers"]))
