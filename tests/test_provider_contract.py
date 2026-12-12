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
ExecutionResult = providers_pkg.ExecutionResult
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

    async def test_registered_tool_names_are_stable_across_reloads_and_upgrade(self):
        for mode in ("fresh", "existing", "explicit"):
            root = Path(self.tempdir.name) / mode
            root.mkdir()
            if mode == "existing":
                old_db = root / "plugin_data" / main.PLUGIN_NAME / "management.sqlite3"
                old_db.parent.mkdir(parents=True)
                old_db.touch()
            selected = None
            if mode == "explicit":
                selected = [{"source": "plugin", "kind": "tool", "source_id": f"sl251/{main.PLUGIN_NAME}",
                             "items": ["e2b_sandbox_pause"]}]
            names = []
            context = types.SimpleNamespace(
                add_llm_tools=lambda *tools: names.extend(t.name for t in tools),
                persona_manager=types.SimpleNamespace(personas=[{"tools": selected}]),
            )
            with patch.object(main, "get_astrbot_data_path", return_value=str(root)):
                for _ in range(2):
                    names.clear()
                    plugin = main.Main(context, {"enable_user_whitelist": False})
                    try:
                        prefix = "cloud" if mode == "fresh" else "e2b"
                        self.assertEqual(len(set(names)), 8)
                        self.assertTrue(all(n.startswith(prefix + "_sandbox_") for n in names))
                    finally:
                        await plugin.terminate()

    def test_legacy_key_migration_does_not_rebind_other_accounts(self):
        with patch.object(self.plugin._key_pool, "legacy_id", self.plugin._key_pool._order[0]):
            for provider_id in ("freestyle", "e2b"):
                self.plugin._update_sandbox_session(
                    provider_id, "example", status="paused", provider_id=provider_id,
                    account_id="dedicated" if provider_id == "e2b" else "",
                )
            self.plugin._load_sandbox_sessions()
            for meta in self.plugin.sandbox_sessions.values():
                self.assertFalse(meta.get("key_id"))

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

        account = self.plugin._resource_pool.save_account(
            provider_id="mock_cloud", alias="cloud", api_key="test-only-cloud",
        )
        event = Event("u1")
        session_id = self.plugin._get_session_id(event)
        handle = MockCloudHandle("mc-001", work_dir="/workspace", upload_dir="/workspace/uploads")
        mock_prov.handles["mc-001"] = handle

        self.plugin._update_sandbox_session(
            session_id,
            "mc-001",
            status="running",
            key_id=account["credentials"][0]["fingerprint"],
            account_id=account["account_id"],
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

        # 已有 sandbox_id 且 inventory_list=False 时仍能走单实例 get_info 对账
        findings, _, _, _ = await self.plugin._web_panel._cloud.scan()
        self.assertFalse(any(f[1] == session_id for f in findings))

        # 云端已暂停而本地记录为 running 时，单实例核对识别 mismatch
        handle.paused = True
        findings, _, _, _ = await self.plugin._web_panel._cloud.scan()
        self.assertTrue(any(f[0] == "mismatch" and f[1] == session_id and f[4] == "paused" for f in findings))

        # 云端已销毁时，单实例核对识别 expired
        del mock_prov.handles["mc-001"]
        findings, _, _, _ = await self.plugin._web_panel._cloud.scan()
        self.assertTrue(any(f[0] == "expired" and f[1] == session_id for f in findings))

        # 缺少 sandbox_id 的未确认记录遇 inventory_list=False 时标记 provider_unsupported
        self.plugin._update_sandbox_session(
            session_id,
            "",
            status="starting",
            request_id="a" * 32,
            key_id=account["credentials"][0]["fingerprint"],
            account_id=account["account_id"],
            provider_id="mock_cloud",
        )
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

    async def test_pause_mode_none_lifecycle_and_idle_kill(self):
        class NonPausableProvider(MockCloudProvider):
            provider_id = "ephemeral_cloud"
            display_name = "Ephemeral Cloud"

            @property
            def capabilities(self):
                return CapabilityFlags(
                    native_code_interpreter=True,
                    pause_mode=PauseMode.NONE,
                    reconnect=True,
                    extend_timeout=False,
                    inventory_list=False,
                )

            async def create(self, *, api_key: str, timeout: int, proxy: str = "", template: str = "", metadata=None, on_start=None, check_available=None, options=None):
                if on_start:
                    on_start()
                handle = MockCloudHandle("ep-001", work_dir=self.work_dir, upload_dir=self.upload_dir)
                handle.provider_id = self.provider_id
                handle.capabilities = self.capabilities
                self.handles[handle.sandbox_id] = handle
                return handle

        eph = NonPausableProvider()
        self.plugin._providers.register(eph)
        self.plugin._resource_pool.save_account(provider_id="ephemeral_cloud", alias="test", api_key="test-only-cloud")
        self.plugin.config["default_provider"] = "ephemeral_cloud"
        self.plugin.config["idle_pause_seconds"] = 5

        event = Event("u_eph")
        session_id = self.plugin._get_session_id(event)
        out = await self.plugin.run_python_code(event, code="print('hi')", auto_pause=True)
        self.assertIn("Provider does not support pause", out)
        self.assertEqual(self.plugin.sandbox_sessions[session_id]["status"], "running")

        # 面板中 can_pause 必须为 False
        snap = self.plugin._web_panel.snapshot()
        row = next(item for item in snap["sessions"] if item["sandbox_id"] == "ep-001")
        self.assertFalse(row["can_pause"])

        # 手动调用暂停返回明确不支持提示
        pause_msg = await self.plugin.pause_session_sandbox(event)
        self.assertIn("does not support pausing", pause_msg)

        # 空闲超时后维护循环直接销毁并释放并发槽位（绝不卡在 unknown 无限重试）
        self.plugin.sandbox_sessions[session_id]["last_active"] = 0.0
        await self.plugin._maintain_sessions()
        self.assertNotIn(session_id, self.plugin.sandbox_sessions)
        self.assertIn("ep-001", eph.killed)
        self.assertNotIn(session_id, self.plugin._capacity.occupied)

    async def test_set_timeout_bool_semantics_and_execution_result_consumption(self):
        raw_without_timeout = types.SimpleNamespace(sandbox_id="raw-1")
        raw_with_timeout = types.SimpleNamespace(sandbox_id="raw-2", set_timeout=AsyncMock())
        h1 = E2BSandboxHandle(raw_without_timeout)
        h2 = E2BSandboxHandle(raw_with_timeout)
        self.assertFalse(await h1.set_timeout(120))
        self.assertTrue(await h2.set_timeout(120))
        raw_with_timeout.set_timeout.assert_awaited_once_with(120)

        # 测试 ExecutionResult 标准输出、变量重置通知与执行消费
        mock_prov = MockCloudProvider()
        self.plugin._providers.register(mock_prov)
        self.plugin._resource_pool.save_account(provider_id="mock_cloud", alias="test", api_key="test-only-cloud")
        self.plugin.config["default_provider"] = "mock_cloud"
        event = Event("u_res")
        session_id = self.plugin._get_session_id(event)
        handle = MockCloudHandle("mc-001")
        mock_prov.handles["mc-001"] = handle

        async def first_exec(sandbox, full_code, *, timeout, on_stdout=None, on_stderr=None, on_result=None):
            return ExecutionResult(stdout="first ok", text="42", variables_reset=False)

        async def second_exec(sandbox, full_code, *, timeout, on_stdout=None, on_stderr=None, on_result=None):
            return ExecutionResult(stdout="second ok", stderr="warn msg", variables_reset=True)

        with patch.object(self.plugin, "_execute_python_code", side_effect=first_exec):
            res1 = await self.plugin.run_python_code(event, code="x = 42", auto_pause=False)
        self.assertIn("first ok", res1)
        self.assertIn("RESULT:\n42", res1)
        self.assertNotIn("variables were reset", res1)

        with patch.object(self.plugin, "_execute_python_code", side_effect=second_exec):
            res2 = await self.plugin.run_python_code(event, code="print('x')", auto_pause=False)
        self.assertIn("second ok", res2)
        self.assertIn("STDERR:\nwarn msg", res2)
        self.assertIn("In-memory Python variables were reset", res2)
        self.assertIn("/workspace", res2)
        self.assertIn(session_id, self.plugin.sandbox_sessions)
