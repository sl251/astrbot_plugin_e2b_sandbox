"""Phase 2B 多云凭据池、四态额度账本、路由调度、Saved VM 保留 与多云对账测试。"""

import asyncio
import importlib
import json
import sqlite3
import tempfile
import time
import types
import unittest
from pathlib import Path
from unittest.mock import AsyncMock, patch

from helpers import Event, FakeSDK, Query, State, TestDirectory, load_main

main = load_main()
providers_pkg = importlib.import_module(f"{main.__package__}.providers")
pool_mod = importlib.import_module(f"{main.__package__}.resource_pool")

CapabilityFlags = providers_pkg.CapabilityFlags
CloudSandboxInfo = providers_pkg.CloudSandboxInfo
ExecutionResult = providers_pkg.ExecutionResult
PauseMode = providers_pkg.PauseMode
ProviderErrorKind = providers_pkg.ProviderErrorKind
SandboxHandle = providers_pkg.SandboxHandle
SandboxProvider = providers_pkg.SandboxProvider


class FakeMultiHandle(SandboxHandle):
    """可配置工作目录、休眠模式及返回值的小型多云模拟沙箱句柄。"""

    def __init__(self, sandbox_id: str, provider_id: str, *, pause_mode=PauseMode.MEMORY_AND_DISK):
        self.sandbox_id = sandbox_id
        self.provider_id = provider_id
        self.work_dir = "/workspace"
        self.upload_dir = "/workspace/uploads"
        self.capabilities = CapabilityFlags(
            native_code_interpreter=True,
            pause_mode=pause_mode,
            reconnect=True,
            extend_timeout=True,
            inventory_list=True,
            metadata_filter=True,
            quota_query=True,
            custom_template=True,
        )
        self.paused = False
        self.killed = False
        self.files = {}

    async def run_command(self, command: str, timeout: int = 60):
        return types.SimpleNamespace(exit_code=0, stdout="", stderr="")

    async def run_python_native(self, code: str, *, timeout=60, on_stdout=None, on_stderr=None, on_result=None):
        if on_stdout:
            on_stdout(f"ran@{self.provider_id}:{self.sandbox_id}")
        return ExecutionResult(text=f"ok:{self.provider_id}")

    async def read_bytes(self, path: str) -> bytes:
        return self.files.get(path, b"")

    async def write_bytes(self, path: str, data: bytes) -> None:
        self.files[path] = bytes(data)

    async def pause(self):
        self.paused = True

    async def kill(self):
        self.killed = True

    async def set_timeout(self, timeout: int) -> bool:
        return True


class FakeCloudProvider(SandboxProvider):
    """带选项记录、拒签模拟与云端列表控制的模拟多云 Provider。"""

    def __init__(self, provider_id: str, display_name: str, *, default_lane: str = "free"):
        self._pid = provider_id
        self._dname = display_name
        self._dlane = default_lane
        self.instances: dict[str, CloudSandboxInfo] = {}
        self.handles: dict[str, FakeMultiHandle] = {}
        self.create_calls: list[dict] = []
        self.reject_next_create = False
        self.reject_status = 402
        self.counter = 0

    @property
    def provider_id(self) -> str:
        return self._pid

    @property
    def display_name(self) -> str:
        return self._dname

    @property
    def default_lane(self) -> str:
        return self._dlane

    @property
    def capabilities(self) -> CapabilityFlags:
        return CapabilityFlags(
            native_code_interpreter=True,
            pause_mode=PauseMode.MEMORY_AND_DISK,
            reconnect=True,
            extend_timeout=True,
            inventory_list=True,
            metadata_filter=True,
            quota_query=True,
            custom_template=True,
        )

    def is_available(self) -> bool:
        return True

    async def create(self, *, api_key, timeout, proxy="", template="", metadata=None, on_start=None, check_available=None, options=None):
        self.create_calls.append({"api_key": api_key, "options": dict(options or {}), "template": template})
        if callable(on_start):
            on_start()
        if self.reject_next_create:
            self.reject_next_create = False
            exc = RuntimeError(f"{self.reject_status}: Quota exhausted")
            exc.status_code = self.reject_status
            raise exc
        self.counter += 1
        sid = f"{self._pid}-{self.counter}"
        handle = FakeMultiHandle(sid, self._pid)
        self.handles[sid] = handle
        self.instances[sid] = CloudSandboxInfo(
            sandbox_id=sid,
            provider_id=self._pid,
            state="running",
            metadata=dict(metadata or {}),
        )
        return handle

    async def connect(self, *, api_key, sandbox_id, timeout, proxy="", options=None):
        self.create_calls.append({"connect": sandbox_id, "api_key": api_key, "options": dict(options or {})})
        handle = self.handles.get(sandbox_id)
        if handle is None:
            raise RuntimeError("404: Sandbox not found")
        handle.paused = False
        if sandbox_id in self.instances:
            self.instances[sandbox_id].state = "running"
        return handle

    async def get_info(self, *, api_key, sandbox_id, proxy="", timeout=20, options=None):
        return self.instances.get(sandbox_id)

    async def list_instances(self, *, api_key, proxy="", metadata=None, limit=100, options=None):
        boxes = list(self.instances.values())
        if metadata:
            boxes = [b for b in boxes if all((b.metadata or {}).get(k) == v for k, v in metadata.items())]
        return boxes, True

    async def pause_by_id(self, *, api_key, sandbox_id, proxy="", options=None):
        if sandbox_id in self.handles:
            self.handles[sandbox_id].paused = True
        if sandbox_id in self.instances:
            self.instances[sandbox_id].state = "paused"

    async def kill_by_id(self, *, api_key, sandbox_id, proxy="", options=None):
        if sandbox_id in self.handles:
            self.handles[sandbox_id].killed = True
        self.handles.pop(sandbox_id, None)
        self.instances.pop(sandbox_id, None)

    def classify_error(self, exc) -> ProviderErrorKind:
        code = getattr(exc, "status_code", None)
        if code == 402:
            return ProviderErrorKind.QUOTA_EXHAUSTED
        if code == 429:
            return ProviderErrorKind.RATE_LIMITED
        if code == 404:
            return ProviderErrorKind.NOT_FOUND
        return ProviderErrorKind.UNKNOWN

    def api_error_status(self, exc):
        return getattr(exc, "status_code", None)

    def is_account_rejection(self, exc) -> bool:
        return getattr(exc, "status_code", None) in (401, 402, 403, 429)


class ResourcePoolAndRouterTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.tempdir = TestDirectory()
        self.data_root = Path(self.tempdir.name)
        FakeSDK.reset()
        self.data_patch = patch.object(main, "get_astrbot_data_path", return_value=self.data_root)
        self.sdk_patch = patch.object(main, "AsyncSandbox", FakeSDK)
        self.query_patch = patch.object(main, "SandboxQuery", Query)
        self.state_patch = patch.object(main, "SandboxState", State)
        self.data_patch.start()
        self.sdk_patch.start()
        self.query_patch.start()
        self.state_patch.start()
        self.plugin = main.Main(
            types.SimpleNamespace(add_llm_tools=lambda *tools: None),
            {
                "e2b_api_keys": ["e2b_legacy_secret_alpha # 主力E2B"],
                "enable_user_whitelist": False,
            },
        )
        self.addAsyncCleanup(self._cleanup_plugin)

    async def _cleanup_plugin(self):
        try:
            await self.plugin.terminate()
        finally:
            self.state_patch.stop()
            self.query_patch.stop()
            self.sdk_patch.stop()
            self.data_patch.stop()
            self.tempdir.cleanup()

    def test_encrypted_credential_storage_and_global_redaction(self):
        pool = self.plugin._resource_pool
        secret = "bl_super_secret_token_987654321"
        saved = pool.save_account(
            provider_id="blaxel",
            alias="Blaxel 测试账号",
            lane="free",
            priority=5,
            options={"workspace": "ws-alpha"},
            api_key=secret,
            key_alias="主 Token",
        )
        acc_id = saved["account_id"]

        # 确认 SQLite 磁盘文件中不出现明文 secret
        db_path = self.plugin._plugin_data_dir / "management.sqlite3"
        conn = sqlite3.connect(db_path)
        try:
            rows = conn.execute("SELECT secret_enc FROM account_credentials WHERE account_id = ?", (acc_id,)).fetchall()
        finally:
            conn.close()
        self.assertEqual(len(rows), 1)
        self.assertTrue(rows[0][0].startswith("v1:"))
        self.assertNotIn(secret, rows[0][0])

        # 解密还原与跨供应商脱敏一致
        owner_key, owner_opts, resolved_acc, _ = pool.resolve_owner(provider_id="blaxel", account_id=acc_id)
        self.assertEqual(owner_key, secret)
        self.assertEqual(owner_opts, {"workspace": "ws-alpha"})
        self.assertEqual(resolved_acc, acc_id)
        self.assertNotIn(secret, self.plugin._key_pool.redact(f"auth fail token={secret}"))
        self.assertIn("[REDACTED]", self.plugin._key_pool.redact(f"auth fail token={secret}"))

        # 导出账号视图中绝不包含明文 secret
        serialized = json.dumps(pool.list_accounts(), ensure_ascii=False)
        self.assertNotIn(secret, serialized)
        self.assertNotIn("e2b_legacy_secret_alpha", serialized)

    def test_four_state_quota_and_calibration(self):
        pool = self.plugin._resource_pool

        # 1. 本地免费估算（e2b_legacy 默认 $100）
        legacy_acc = next(a for a in pool.list_accounts() if a["account_id"] == pool_mod.LEGACY_E2B_ACCOUNT_ID)
        self.assertEqual(legacy_acc["quota"]["quota_source"], "local_estimate")
        self.assertEqual(legacy_acc["quota"]["remaining_usd"], 100.0)

        # 2. 手动校准账本并扣减校准后新产生的时长花费
        pool.record_runtime_usage(pool_mod.LEGACY_E2B_ACCOUNT_ID, "e2b", 3600.0)
        pool.calibrate_quota(pool_mod.LEGACY_E2B_ACCOUNT_ID, 42.5)
        calibrated = next(a for a in pool.list_accounts() if a["account_id"] == pool_mod.LEGACY_E2B_ACCOUNT_ID)
        self.assertEqual(calibrated["quota"]["quota_source"], "calibrated_ledger")
        self.assertEqual(calibrated["quota"]["remaining_usd"], 42.5)

        pool.record_runtime_usage(pool_mod.LEGACY_E2B_ACCOUNT_ID, "e2b", 3600.0)  # 再扣约 $0.117
        after_run = next(a for a in pool.list_accounts() if a["account_id"] == pool_mod.LEGACY_E2B_ACCOUNT_ID)
        self.assertLess(after_run["quota"]["remaining_usd"], 42.5)
        self.assertAlmostEqual(after_run["quota"]["remaining_usd"], 42.5 - 0.117, places=2)

        # 清除校准回到 local_estimate
        pool.calibrate_quota(pool_mod.LEGACY_E2B_ACCOUNT_ID, None)
        reset_acc = next(a for a in pool.list_accounts() if a["account_id"] == pool_mod.LEGACY_E2B_ACCOUNT_ID)
        self.assertEqual(reset_acc["quota"]["quota_source"], "local_estimate")

        # 3. 官方 fleet_counts 实测（Freestyle）
        fs_acc = pool.save_account(provider_id="freestyle", alias="Freestyle主号", api_key="fs_k1")
        pool.record_health(
            fs_acc["account_id"],
            ok=True,
            quota_payload={"fleet_counts": {"total": 4, "running": 1, "suspended": 3}, "saved_vm_limit": 10},
        )
        fs_view = next(a for a in pool.list_accounts(provider_id="freestyle"))
        self.assertEqual(fs_view["quota"]["quota_source"], "fleet_counts")
        self.assertEqual(fs_view["quota"]["saved_vm_count"], 4)
        self.assertEqual(fs_view["quota"]["saved_vm_limit"], 10)

        # 4. 未知状态（Blaxel 无预算基线）
        bx_acc = pool.save_account(provider_id="blaxel", alias="Blaxel未知", api_key="bx_k1")
        bx_view = next(a for a in pool.list_accounts(provider_id="blaxel"))
        self.assertEqual(bx_view["quota"]["quota_source"], "unknown")
        self.assertIsNone(bx_view["quota"]["remaining_usd"])

    async def test_missing_provider_account_never_borrows_legacy_key(self):
        plugin = self.plugin
        cloud = FakeCloudProvider("freestyle", "Freestyle")
        plugin._providers.register(cloud)
        plugin.config["default_provider"] = "freestyle"
        event = Event()
        policy = plugin._group_provider_policy(event)
        self.assertIsNone(plugin._router.simulate(group_policy=policy)["selected"])
        self.assertIn("没有可用", await plugin.run_python_code(event, "print(1)"))
        self.assertEqual(cloud.create_calls, [])
        self.assertFalse(plugin._capacity.occupied)
        key_id = plugin._key_pool._order[0]
        for account_id in ("", "e2b_legacy"):
            with self.assertRaises(RuntimeError):
                plugin._sdk_options(provider_id="freestyle", account_id=account_id, key_id=key_id)
        with self.assertRaises(RuntimeError):
            plugin._sdk_options(provider_id="freestyle")
        account = plugin._resource_pool.save_account(provider_id="freestyle", alias="test", api_key="fake_fs")
        with self.assertRaises(RuntimeError):
            plugin._sdk_options(provider_id="blaxel", account_id=account["account_id"])
        with self.assertRaises(ValueError):
            plugin._resource_pool.save_account(
                account_id=account["account_id"], provider_id="blaxel", alias="test",
            )

    async def test_disabled_legacy_account_stops_resume_but_allows_cleanup(self):
        plugin = self.plugin
        event = Event()
        await plugin.run_python_code(event, "print(1)")
        session = plugin.sandbox_sessions[plugin._get_session_id(event)]
        self.assertEqual(session["status"], "paused")
        self.assertFalse(session.get("account_id"))
        plugin._resource_pool.save_account(
            account_id="e2b_legacy", provider_id="e2b", state="disabled", alias="legacy",
        )
        self.assertIn("停用", await plugin.resume_session_sandbox(event))
        self.assertIn("停用", await plugin.run_python_code(event, "print(2)"))
        self.assertEqual(FakeSDK.connect_count, 0)
        self.assertIn("Sandbox killed", await plugin.kill_session_sandbox(event))

    async def test_policy_changes_while_waiting_for_create_lock(self):
        plugin = self.plugin
        pool, router = plugin._resource_pool, plugin._router
        cloud = FakeCloudProvider("mock_paid", "Paid")
        plugin._providers.register(cloud)
        pool.set_provider_state("e2b", "disabled")
        account = pool.save_account(provider_id="mock_paid", alias="paid", api_key="fake_paid", lane="paid")
        acc_id = account["account_id"]
        lock = pool.creation_lock(account["credentials"][0]["fingerprint"])
        event = Event()
        for change in ("paid", "provider", "quota", "group"):
            with self.subTest(change=change):
                event.unified_msg_origin = "test:GroupMessage:789"
                router.set_routing_config(strategy="round_robin", allow_paid_fallback=True)
                pool.set_provider_state("mock_paid", "enabled")
                pool.calibrate_quota(acc_id, None)
                self.assertIsNotNone(router.simulate()["selected"])
                waiting = asyncio.Event()

                def create_lock(key):
                    waiting.set()
                    return lock

                with patch.object(pool, "creation_lock", side_effect=create_lock):
                    async with lock:
                        work = asyncio.create_task(plugin.run_python_code(event, "print(42)"))
                        await asyncio.wait_for(waiting.wait(), 3)
                        if change == "paid":
                            router.set_routing_config(strategy="round_robin", allow_paid_fallback=False)
                        elif change == "provider":
                            pool.set_provider_state("mock_paid", "disabled")
                        elif change == "quota":
                            pool.calibrate_quota(acc_id, 0)
                        else:
                            plugin.set_group_policy(plugin._group_identity(event), "provider:e2b")
                        self.assertIsNone(router.simulate(group_policy=plugin._group_provider_policy(event))["selected"])
                    self.assertIn("No eligible sandbox account", await asyncio.wait_for(work, 3))
                self.assertEqual(cloud.create_calls, [])
                self.assertFalse(plugin.sandbox_sessions)
                self.assertFalse(plugin._capacity.occupied)

        router.set_routing_config(strategy="priority", allow_paid_fallback=False)
        plugin.set_group_policy(plugin._group_identity(event), f"account:{acc_id}")
        self.assertIn("ran@mock_paid", await plugin.run_python_code(event, "print(43)"))

    async def test_template_and_directories_follow_selected_handle(self):
        plugin = self.plugin
        plugin.config["default_template"] = "legacy-image"
        plugin._resource_pool.set_provider_state("e2b", "disabled")
        cloud = FakeCloudProvider("mock_fs", "FS")
        plugin._providers.register(cloud)
        plugin._resource_pool.save_account(
            provider_id="mock_fs", alias="test", api_key="fake_fs", options={"template": "account-image"},
        )
        for explicit, expected in (("", "account-image"), ("custom", "custom")):
            event = Event(expected)
            sid = plugin._get_session_id(event)
            await plugin.run_python_code(event, "print(1)", template=explicit)
            self.assertEqual(cloud.create_calls[-1]["template"], expected)
            self.assertEqual(plugin.sandbox_sessions[sid]["template"], expected)
            self.assertEqual(plugin._session_work_dirs(sid), ("/workspace", "/workspace/uploads"))
            handle = cloud.handles[plugin.sandbox_sessions[sid]["sandbox_id"]]
            handle.work_dir, handle.upload_dir = "/custom", "/custom/in"
            await plugin.run_python_code(event, "print(2)")
            self.assertEqual(plugin._session_work_dirs(sid), ("/custom", "/custom/in"))
            status = await plugin.get_session_sandbox_status(event)
            for field in ("Provider: mock_fs", "Upload directory: /custom/in", "Pause mode: memory_and_disk"):
                self.assertIn(field, status)
            self.assertNotIn("fake_fs", status)

    def _blaxel_fixture(self):
        plugin = self.plugin
        plugin._start_maintenance = lambda: None
        account = plugin._resource_pool.save_account(
            provider_id="blaxel", alias="Test", options={"workspace": "demo"}, api_key="fake_blaxel",
        )
        boxes = {}

        async def request(method, path, **kwargs):
            if (method, path) == ("POST", "/process"):
                return {"exitCode": 0}
            if path == "/sandboxes":
                if method == "GET":
                    return list(boxes.values())
                meta = kwargs["body"]["metadata"]
                boxes[meta["name"]] = {"metadata": meta, "status": "DEPLOYED"}
                return boxes[meta["name"]]
            return boxes[path.split("/")[-1]]

        provider = plugin._get_provider("blaxel")
        provider._request_json = AsyncMock(side_effect=request)
        provider._request_bytes = AsyncMock(return_value=b"")
        return account, boxes, provider

    async def test_blaxel_releases_three_stale_slots_and_wakes_waiting_e2b_session(self):
        plugin = self.plugin
        account, boxes, provider = self._blaxel_fixture()
        plugin.config["queue_wait_timeout"] = 2
        for i in range(3):
            sid, vm = f"test:friend:stale{i}", f"bx-{i}"
            boxes[vm] = {"metadata": {"name": vm}, "status": "DEPLOYED"}
            plugin._update_sandbox_session(
                sid, vm, provider_id="blaxel", account_id=account["account_id"],
                key_id=account["credentials"][0]["fingerprint"], status="unknown",
            )
            await plugin._capacity.acquire(sid)
        self.assertEqual(len(plugin._capacity.occupied), 3)
        task = asyncio.create_task(plugin.create_session_sandbox(Event("next")))
        for _ in range(100):
            if plugin._capacity.waiting:
                break
            await asyncio.sleep(0.001)
        self.assertEqual(plugin._capacity.waiting, 1)
        await plugin._maintain_sessions()
        self.assertIn("Created sandbox", await task)
        self.assertEqual(FakeSDK.create_count, 1)
        self.assertEqual(plugin._capacity.occupied, {"test:friend:next"})
        for _ in range(2):
            await plugin._maintain_sessions()
        self.assertEqual(provider._request_json.await_count, 3)
        snapshot = plugin._web_panel.snapshot()
        self.assertEqual(snapshot["counts"]["idle"], 3)
        self.assertEqual(snapshot["counts"]["unknown"], 0)
        self.assertEqual(snapshot["counts"]["paused"], 0)
        bx = next(p for p in snapshot["providers"] if p["provider_id"] == "blaxel")
        self.assertEqual((bx["active_sandboxes"], bx["idle_sandboxes"]), (0, 3))
        acc = next(a for a in snapshot["accounts"] if a["account_id"] == account["account_id"])
        self.assertEqual(acc["credentials"][0]["running_sessions"], 0)
        self.assertEqual(acc["bound_sessions"], 3)
        selected = plugin._router.simulate(
            group_policy="account:" + account["account_id"], sandbox_sessions=plugin.sandbox_sessions,
        )["selected"]
        self.assertEqual(selected["active_load"], 0)

    async def test_blaxel_idle_status_resume_and_manual_release(self):
        plugin = self.plugin
        _, boxes, provider = self._blaxel_fixture()
        plugin.config.update(default_provider="blaxel", allow_keep_running=True)
        event = Event("blaxel")
        sid = plugin._get_session_id(event)
        plugin._execute_python_code = AsyncMock(return_value=ExecutionResult(text="42"))
        plugin._snapshot_sandbox_files = AsyncMock(return_value={})
        plugin._handle_generated_files = AsyncMock(return_value=[])
        msg = await plugin.run_python_code(event, "print(42)")
        self.assertIn("Local slot released", msg)
        self.assertNotIn("auto-paused", msg)
        meta = plugin.sandbox_sessions[sid]
        vm, since = meta["sandbox_id"], meta["idle_at"]
        self.assertEqual(meta["status"], "idle")
        self.assertNotIn("paused_at", meta)
        self.assertFalse(plugin._capacity.occupied)
        self.assertNotIn(sid, plugin._active_account_runs)
        self.assertEqual(plugin._usage.db.execute("SELECT COUNT(*) FROM running").fetchone()[0], 0)
        self.assertIn("Status: idle", await plugin.get_session_sandbox_status(event))
        self.assertIn("Local slot released", await plugin.pause_session_sandbox(event))
        self.assertEqual(meta["idle_at"], since)
        self.assertFalse(plugin._capacity.occupied)
        findings, *_ = await plugin._web_panel._cloud.scan()
        self.assertFalse(findings)
        self.assertEqual(len(boxes), 1)

        self.assertIn("kept running", await plugin.run_python_code(event, "print(43)", auto_pause=False))
        self.assertEqual(plugin.sandbox_sessions[sid]["sandbox_id"], vm)
        self.assertIn("Status: running", await plugin.get_session_sandbox_status(event))
        self.assertIn(sid, plugin._capacity.occupied)
        self.assertIn(sid, plugin._active_account_runs)
        self.assertNotIn("idle_at", plugin.sandbox_sessions[sid])
        panel = plugin._web_panel
        row = panel.snapshot()["sessions"][0]
        self.assertTrue(row["automatic_standby"] and row["can_pause"])
        result = await panel._perform(sid, {
            "action": "pause", "session_ref": row["session_ref"], "expected_sandbox_id": vm,
            "expected_version": row["version"], "confirm": True,
        })
        self.assertEqual(result["outcome"], "idle")
        self.assertFalse(panel.snapshot()["sessions"][0]["can_pause"])
        self.assertFalse(plugin._capacity.occupied)
        self.assertIn("Connected to existing sandbox", await plugin.resume_session_sandbox(event))
        self.assertIn(sid, plugin._capacity.occupied)
        plugin.sandbox_sessions[sid]["last_active"] -= 120
        await plugin._maintain_sessions()
        self.assertFalse(plugin._capacity.occupied)
        provider._request_bytes.assert_not_awaited()

    async def test_blaxel_inventory_recovers_deployed_instance_without_leaking_slot(self):
        plugin = self.plugin
        self._blaxel_fixture()
        plugin.config["default_provider"] = "blaxel"
        event = Event("recovery")
        sid = plugin._get_session_id(event)
        await plugin.create_session_sandbox(event)
        meta = plugin.sandbox_sessions[sid]
        vm = meta["sandbox_id"]
        meta.update(sandbox_id="", status="unknown")
        cloud = plugin._web_panel._cloud
        findings, *_ = await cloud.scan()
        self.assertEqual(len(findings), 1)
        self.assertEqual(findings[0][0], "unconfirmed")
        self.assertEqual(findings[0][3:5], (vm, "deployed"))
        await cloud.repair(findings[0])
        self.assertEqual((meta["sandbox_id"], meta["status"]), (vm, "idle"))
        self.assertFalse(plugin._capacity.occupied)

    async def test_blaxel_idle_survives_reload_and_expires_once(self):
        plugin = self.plugin
        _, _, provider = self._blaxel_fixture()
        plugin.config["default_provider"] = "blaxel"
        event = Event("retention")
        sid = plugin._get_session_id(event)
        await plugin.create_session_sandbox(event)
        await plugin.pause_session_sandbox(event)
        meta = plugin.sandbox_sessions[sid]
        since = meta["idle_at"] = time.time() - 13 * 3600
        plugin._save_sandbox_sessions()
        await plugin.terminate()
        self.plugin = main.Main(plugin.context, plugin.config)
        reloaded = self.plugin
        reloaded._providers.register(provider)
        reloaded._start_maintenance = lambda: None
        self.assertFalse(reloaded._capacity.occupied)
        self.assertEqual(reloaded.sandbox_sessions[sid]["idle_at"], since)
        paused = CloudSandboxInfo(sandbox_id=meta["sandbox_id"], provider_id="blaxel", state="paused")
        await reloaded._apply_cloud_state(sid, paused)
        self.assertEqual(reloaded.sandbox_sessions[sid]["paused_at"], since)
        await reloaded._refresh_session_state(sid)
        self.assertEqual(reloaded.sandbox_sessions[sid]["idle_at"], since)
        await reloaded._maintain_sessions()
        self.assertNotIn(sid, reloaded.sandbox_sessions)
        provider._request_bytes.assert_awaited_once()
        self.assertEqual(provider._request_bytes.await_args.args[0], "DELETE")

    async def test_blaxel_pending_scale_to_zero_retains_slot_until_confirmed(self):
        plugin = self.plugin
        acc = plugin._resource_pool.save_account(provider_id="blaxel", alias="test", api_key="fake_bx")
        sid = "test:friend:scale"
        plugin._update_sandbox_session(
            sid, "bx-1", provider_id="blaxel", account_id=acc["account_id"],
            key_id=acc["credentials"][0]["fingerprint"], status="running",
        )
        await plugin._capacity.acquire(sid)
        provider = plugin._get_provider("blaxel")
        with patch.object(provider, "get_info", side_effect=TimeoutError), patch.object(plugin, "_stop_runtime") as stop:
            self.assertFalse(await plugin._pause_session_safely(sid))
            self.assertIn(sid, plugin._capacity.occupied)
            stop.assert_not_called()
        info = CloudSandboxInfo(sandbox_id="bx-1", provider_id="blaxel", state="running")
        with patch.object(provider, "get_info", return_value=info), patch.object(plugin, "_stop_runtime") as stop:
            self.assertFalse(await plugin._pause_session_safely(sid))
            self.assertIn(sid, plugin._capacity.occupied)
            stop.assert_not_called()
            self.assertNotEqual(plugin.sandbox_sessions[sid]["status"], "paused")
            info.state = "paused"
            self.assertTrue(await plugin._pause_session_safely(sid))
            self.assertNotIn(sid, plugin._capacity.occupied)
            stop.assert_called_once()

    async def test_router_strategies_paid_lock_draining_and_failover(self):
        free_cloud = FakeCloudProvider("mock_free", "Mock Free")
        paid_cloud = FakeCloudProvider("mock_paid", "Mock Paid", default_lane="paid")
        self.plugin._providers.register(free_cloud)
        self.plugin._providers.register(paid_cloud)

        pool = self.plugin._resource_pool
        router = self.plugin._router

        # 停用内置 e2b，专注测试自定义云的路由顺序
        pool.set_provider_state("e2b", "disabled")
        acc_free = pool.save_account(
            provider_id="mock_free", alias="免费高优", lane="free", priority=20,
            options={"region": "us-east"}, api_key="secret_free_1",
        )
        acc_paid = pool.save_account(
            provider_id="mock_paid", alias="付费高优", lane="paid", priority=1,
            options={"tier": "pro"}, api_key="secret_paid_1",
        )

        # 默认 allow_paid_fallback=False 时，即使付费账号 priority=1 也绝不选中
        sim = router.simulate()
        self.assertEqual(sim["selected"]["account_id"], acc_free["account_id"])
        self.assertTrue(any(r["account_id"] == acc_paid["account_id"] and "付费保护锁" in r["reason"] for r in sim["rejected"]))

        # 开启 allow_paid_fallback 并切到 priority 策略后，付费 priority=1 排第一
        router.set_routing_config(strategy="priority", allow_paid_fallback=True)
        sim2 = router.simulate()
        self.assertEqual(sim2["selected"]["account_id"], acc_paid["account_id"])

        # free_first 且 allow_paid_fallback=True 时，mock_free 拒签（402）会自动故障切换到 mock_paid 并带回严格 options
        router.set_routing_config(strategy="free_first", allow_paid_fallback=True)
        free_cloud.reject_next_create = True
        ev1 = Event("user_failover")
        out = await self.plugin.run_python_code(ev1, "print(1)")
        self.assertIn("ran@mock_paid", out)
        sid1 = self.plugin._get_session_id(ev1)
        meta1 = self.plugin.sandbox_sessions[sid1]
        self.assertEqual(meta1["provider_id"], "mock_paid")
        self.assertEqual(meta1["account_id"], acc_paid["account_id"])
        self.assertEqual(paid_cloud.create_calls[0]["options"], {"tier": "pro"})

        # 供应商切为 draining（停新）后：已有会话继续可用，新会话跳过 mock_paid
        pool.set_provider_state("mock_paid", "draining")
        out_reconnect = await self.plugin.run_python_code(ev1, "print(2)")
        self.assertIn("ran@mock_paid", out_reconnect)

        # 清空 free_cloud 冷却并切回 free_first，确认群聊 provider_policy 可强制绑定账号
        pool._cooldown_until.clear()
        ev_group = Event("u_g1")
        ev_group.unified_msg_origin = "test:GroupMessage:998877"
        ev_group.message_obj.group_id = "998877"
        grp_id = self.plugin._group_identity(ev_group)
        self.plugin.set_group_policy(grp_id, f"account:{acc_free['account_id']}")
        sim_grp = router.simulate(group_id=grp_id, group_policy=self.plugin._group_provider_policy(ev_group))
        self.assertEqual(sim_grp["selected"]["account_id"], acc_free["account_id"])

        # 供应商设为 disabled 后，已有会话拒绝执行（但可正常 kill）
        pool.set_provider_state("mock_paid", "disabled")
        res_disabled = await self.plugin.run_python_code(ev1, "print(3)")
        self.assertIn("停用", res_disabled)
        kill_msg = await self.plugin.kill_session_sandbox(ev1)
        self.assertNotIn(sid1, self.plugin.sandbox_sessions)
        self.assertIn("Sandbox killed.", kill_msg)

    async def test_freestyle_full_account_preserves_workspaces(self):
        fs_prov = FakeCloudProvider("freestyle", "Freestyle")
        self.plugin._providers.register(fs_prov)
        pool = self.plugin._resource_pool
        pool.set_provider_state("e2b", "disabled")
        acc_fs = pool.save_account(provider_id="freestyle", alias="FS主", api_key="fs_lru_key")

        # 构造 10 个已暂停 Freestyle 沙箱（saved_vm_limit = 10），按时间从旧到新排列
        now = time.time()
        for idx in range(10):
            sid = f"fs_sess_{idx}"
            box_id = f"freestyle-old-{idx}"
            fs_prov.handles[box_id] = FakeMultiHandle(box_id, "freestyle")
            fs_prov.instances[box_id] = CloudSandboxInfo(
                sandbox_id=box_id, provider_id="freestyle", state="paused", metadata={}
            )
            ts = now - 120 + idx
            self.plugin.sandbox_sessions[sid] = {
                "sandbox_id": box_id,
                "status": "paused",
                "provider_id": "freestyle",
                "account_id": acc_fs["account_id"],
                "key_id": pool.fingerprint("fs_lru_key"),
                "paused_at": ts,
                "last_active": ts,
                "created_at": ts - 60,
                "work_dir": "/workspace",
                "upload_dir": "/workspace/uploads",
            }

        # 免费层满额时跳过该账号，付费账号以云端实际结果为准。两种情况都保留工作区。
        self.assertIsNone(self.plugin._router.simulate(sandbox_sessions=self.plugin.sandbox_sessions)["selected"])
        self.assertIn("休眠", await self.plugin.run_python_code(Event("free"), "print(1)"))
        self.assertFalse(fs_prov.create_calls)
        pool.save_account(provider_id="freestyle", alias="FS主", account_id=acc_fs["account_id"], lane="paid")
        fs_prov.reject_next_create = True
        self.plugin._router.set_routing_config(strategy="priority", allow_paid_fallback=True)
        out = await self.plugin.run_python_code(Event("paid"), "print(2)")
        self.assertIn("402", out)
        self.assertEqual(len(fs_prov.instances), 10)
        self.assertIn("fs_sess_0", self.plugin.sandbox_sessions)
        usage = self.plugin._usage.get_account_monthly_usage()
        self.assertEqual(usage[acc_fs["account_id"]]["calls"], 1)
        self.assertNotIn("e2b_legacy", usage)

    async def test_custom_endpoint_estimates_and_paid_modes(self):
        pool, router = self.plugin._resource_pool, self.plugin._router
        a = pool.save_account(provider_id="e2b_compatible", alias="Self", api_key="custom-key",
                              options={"preset": "custom", "domain": "test.example.org"})
        pool.record_runtime_usage(a["account_id"], "e2b_compatible", 360000)
        self.assertIsNone(pool.list_accounts("e2b_compatible")[0]["quota"]["remaining_usd"])
        self.assertIsNotNone(router.simulate(group_policy="account:" + a["account_id"])["selected"])
        paid = pool.save_account(provider_id="e2b", alias="Paid", priority=1, lane="paid", api_key="paid-key")
        for strategy in ("priority", "round_robin", "least_loaded", "free_first"):
            router.set_routing_config(strategy=strategy, allow_paid_fallback=True, paid_mode="fallback")
            for _ in range(4):
                self.assertEqual(router.simulate()["selected"]["lane"], "free")
                chain = await router.select_candidates()
                self.assertEqual(chain[-1]["account_id"], paid["account_id"])
        router.set_routing_config(strategy="priority", allow_paid_fallback=True)
        self.assertEqual(router.simulate()["selected"]["lane"], "paid")
        router.set_routing_config(strategy="priority", allow_paid_fallback=False)
        self.assertFalse(any(r["lane"] == "paid" for r in router.simulate()["backups"]))

    async def test_paid_fallback_rechecks_before_create_and_preserves_direct_binding(self):
        p = self.plugin
        pool, router = p._resource_pool, p._router
        free = FakeCloudProvider("mock_free", "Free")
        paid = FakeCloudProvider("mock_paid", "Paid")
        p._providers.register(free)
        p._providers.register(paid)
        pool.set_provider_state("e2b", "disabled")
        a = pool.save_account(provider_id="mock_free", alias="免费", api_key="synthetic-free")
        b = pool.save_account(provider_id="mock_paid", alias="付费", lane="paid", priority=1, api_key="synthetic-paid")
        router.set_routing_config(strategy="priority", allow_paid_fallback=True)
        candidate = (await router.select_candidates())[0]
        self.assertEqual(candidate["account_id"], b["account_id"])
        router.set_routing_config(strategy="priority", allow_paid_fallback=True, paid_mode="fallback")
        self.assertFalse(router.still_eligible(candidate, group_policy="", sandbox_sessions={}))
        self.assertTrue(router.still_eligible(candidate, group_policy="account:" + b["account_id"], sandbox_sessions={}))
        free.reject_next_create = True
        result = await p.run_python_code(Event("retry"), "print(42)")
        self.assertIn("ran@mock_paid", result)
        self.assertEqual(len(free.create_calls), 1)
        self.assertEqual(len(paid.create_calls), 1)
        calls = p._usage.get_account_monthly_usage()
        self.assertEqual({k: v["calls"] for k, v in calls.items()}, {a["account_id"]: 1, b["account_id"]: 1})
        self.assertEqual(p._usage.overview()["recent"][-1]["account_id"], b["account_id"])

    async def test_multi_cloud_check_and_orphan_repair_with_account_options(self):
        bx_prov = FakeCloudProvider("blaxel", "Blaxel")
        self.plugin._providers.register(bx_prov)
        pool = self.plugin._resource_pool
        bx_acc = pool.save_account(
            provider_id="blaxel",
            alias="Blaxel对账号",
            options={"workspace": "ws-prod"},
            api_key="bx_scan_secret",
        )
        # 在 Blaxel 云端构造一台本插件名下但本地未登记的孤儿沙箱
        bx_prov.handles["bx-orphan-1"] = FakeMultiHandle("bx-orphan-1", "blaxel")
        bx_prov.instances["bx-orphan-1"] = CloudSandboxInfo(
            sandbox_id="bx-orphan-1",
            provider_id="blaxel",
            state="paused",
            metadata={
                "plugin": main.PLUGIN_NAME,
                "installation": self.plugin._usage.installation_id,
                "request_id": "a" * 32,
            },
        )
        cloud_check = self.plugin._web_panel._cloud
        findings, incomplete, reasons, _ = await cloud_check.scan()
        self.assertEqual(incomplete, [])
        self.assertEqual(reasons, {})
        orphans = [f for f in findings if f[0] == "orphan" and f[3] == "bx-orphan-1"]
        self.assertEqual(len(orphans), 1)
        await cloud_check.repair(orphans[0])
        self.assertNotIn("bx-orphan-1", bx_prov.instances)

    async def test_review_hardening_paid_lock_config_readonly_and_freestyle_caps(self):
        pool = self.plugin._resource_pool
        router = self.plugin._router

        # 1) provider:<paid_provider> 在关闭付费兜底时也必须受保护锁拦截
        paid_cloud = FakeCloudProvider("mock_paid", "MockPaid", default_lane="paid")
        self.plugin._providers.register(paid_cloud)
        acc_paid = pool.save_account(
            provider_id="mock_paid", alias="付费账号", lane="paid", priority=1, api_key="paid_lock_key",
        )
        router.set_routing_config(strategy="free_first", allow_paid_fallback=False)
        sim_locked = router.simulate(group_id="g_paid_test", group_policy="provider:mock_paid")
        self.assertIsNone(sim_locked["selected"])
        self.assertTrue(any(r["account_id"] == acc_paid["account_id"] and "付费保护锁" in r["reason"] for r in sim_locked["rejected"]))

        # 2) config 来源账号校准额度/健康度后仍保留 readonly_keys=True 和 source='config'
        cfg_plugin = main.Main(
            types.SimpleNamespace(add_llm_tools=lambda *a: None),
            config={
                "e2b_api_keys": [],
                "provider_accounts": [
                    {
                        "account_id": "cfg_bx",
                        "provider_id": "blaxel",
                        "alias": "YAML账号",
                        "lane": "free",
                        "priority": 15,
                        "options": {"workspace": "yaml-ws"},
                        "api_keys": ["yaml-ws:split_secret_value_1234"],
                    }
                ],
            },
        )
        try:
            cfg_pool = cfg_plugin._resource_pool
            cfg_pool.calibrate_quota("cfg_bx", 100.0)
            cfg_pool.record_health("cfg_bx", ok=True)
            cfg_snap = next(a for a in cfg_pool.list_accounts() if a["account_id"] == "cfg_bx")
            self.assertEqual(cfg_snap["source"], "config")
            self.assertTrue(cfg_snap["readonly_keys"])
            # Blaxel 冒号拆分口令脱敏后不能泄漏裸 secret
            self.assertNotIn("split_secret_value_1234", cfg_pool.redact("Bearer split_secret_value_1234"))

            # 3) add_credential 对同一凭证幂等去重
            c1 = pool.add_credential(account_id=acc_paid["account_id"], secret="dup_secret_xyz", alias="主1")
            c2 = pool.add_credential(account_id=acc_paid["account_id"], secret="dup_secret_xyz", alias="主2")
            self.assertEqual(c1, c2)
            acc_paid_obj = pool.get_internal_account(acc_paid["account_id"])
            self.assertEqual(len([c for c in acc_paid_obj["credentials"] if c["cred_id"] == c1]), 1)

            # 4) 跨月累计校准消耗不重置；Blaxel 的实例统计不能覆盖金额
            with patch.object(cfg_plugin._usage, "get_account_monthly_usage", return_value={"cfg_bx": {"calls": 0, "runtime_seconds": 0.0, "estimated_cost_usd": 0.0}}), \
                 patch.object(cfg_plugin._usage, "get_account_lifetime_cost", return_value={"cfg_bx": 25.0}):
                quota_rollover = cfg_pool.compute_quota(cfg_pool.get_internal_account("cfg_bx"))
                self.assertEqual(quota_rollover["quota_source"], "calibrated_ledger")
                self.assertEqual(quota_rollover["remaining_usd"], 75.0)
            cfg_pool.record_health("cfg_bx", ok=True, quota_payload={"saved_count": 7, "running_count": 2, "paused_count": 5})
            quota_after = next(a["quota"] for a in cfg_pool.list_accounts() if a["account_id"] == "cfg_bx")
            self.assertEqual(quota_after["quota_source"], "calibrated_ledger")
            self.assertEqual(quota_after["saved_vm_limit"], 0)
            self.assertEqual(quota_after["saved_vm_count"], 7)
        finally:
            await cfg_plugin.terminate()

        # 5) Freestyle 63 字符截断元数据（SHA-256 为 64 字符）仍可通过 CloudCheck 归属判定
        fs_prov = FakeCloudProvider("freestyle", "Freestyle")
        fs_prov.normalize_metadata = lambda tags: {k: str(v)[:63] for k, v in (tags or {}).items()}
        long_inst = self.plugin._usage.installation_id
        self.assertGreater(len(long_inst), 63)
        valid_req_id = "b" * 32
        normalized = fs_prov.normalize_metadata({
            "plugin": main.PLUGIN_NAME,
            "installation": long_inst,
            "request_id": valid_req_id,
        })
        self.assertEqual(len(normalized["installation"]), 63)
        fs_prov.handles["fs-trunc-1"] = FakeMultiHandle("fs-trunc-1", "freestyle")
        fs_prov.instances["fs-trunc-1"] = CloudSandboxInfo(
            sandbox_id="fs-trunc-1", provider_id="freestyle", state="paused", metadata=normalized,
        )
        self.plugin._providers.register(fs_prov)
        acc_fs = pool.save_account(provider_id="freestyle", alias="FS核验", api_key="fs_chk_key")
        findings, _, _, _ = await self.plugin._web_panel._cloud.scan()
        self.assertTrue(any(f[0] == "orphan" and f[3] == "fs-trunc-1" for f in findings))

        # 6) 休眠不能导致无关工作区被销毁
        now = time.time()
        for idx in range(10):
            sid = f"fs_p_{idx}"
            bid = f"fs-box-p-{idx}"
            fs_prov.handles[bid] = FakeMultiHandle(bid, "freestyle")
            fs_prov.instances[bid] = CloudSandboxInfo(sandbox_id=bid, provider_id="freestyle", state="paused", metadata={})
            self.plugin.sandbox_sessions[sid] = {
                "sandbox_id": bid, "status": "paused", "provider_id": "freestyle",
                "account_id": acc_fs["account_id"], "paused_at": now - 100 + idx, "last_active": now - 100 + idx,
            }
        self.plugin.sandbox_sessions["fs_p_running"] = {
            "sandbox_id": "fs-box-running", "status": "running", "provider_id": "freestyle",
            "account_id": acc_fs["account_id"], "last_active": now,
        }
        fs_prov.handles["fs-box-running"] = FakeMultiHandle("fs-box-running", "freestyle")
        await self.plugin._pause_session_safely("fs_p_running")
        paused_fs = [m for m in self.plugin.sandbox_sessions.values() if m.get("provider_id") == "freestyle" and m.get("status") == "paused"]
        self.assertEqual(len(paused_fs), 11)
        self.assertIn("fs_p_0", self.plugin.sandbox_sessions)


if __name__ == "__main__":
    unittest.main()
