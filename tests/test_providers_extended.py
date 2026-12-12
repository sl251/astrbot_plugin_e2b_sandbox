"""Phase 2A 扩展适配器、配额查询、开放 Entry Points 审核与 SSRF 回归测试。"""

import json
import threading
import types
import unittest
import urllib.parse
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from unittest.mock import patch

from helpers import FakeSandbox, FakeSDK, Query, State, load_main

main_mod = load_main()

from sandbox_plugin_test.providers import (
    BlaxelAPIError,
    BlaxelProvider,
    CapabilityFlags,
    CloudSandboxInfo,
    E2BCompatibleProvider,
    E2BProvider,
    FreestyleProvider,
    PauseMode,
    ProviderErrorKind,
    ProviderRegistry,
    SandboxProvider,
)


def _start_mock_blaxel_server(valid_token: str = "bl_secret", valid_ws: str = "my-ws"):
    state = {
        "seq": 0,
        "sandboxes": {},
        "files": {},
        "create_bodies": [],
        "process_bodies": [],
    }
    lock = threading.Lock()

    class Handler(BaseHTTPRequestHandler):
        def log_message(self, format, *args):
            return

        def _send_json(self, code: int, data):
            body = json.dumps(data).encode("utf-8")
            self.send_response(code)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)

        def _check_auth(self) -> bool:
            if (self.headers.get("Authorization") or "") != f"Bearer {valid_token}":
                self._send_json(401, {"code": "UNAUTHORIZED", "message": "bad key"})
                return False
            if (self.headers.get("X-Blaxel-Workspace") or "") != valid_ws:
                self._send_json(403, {"code": "FORBIDDEN", "message": "bad workspace"})
                return False
            return True

        def _read_body(self) -> bytes:
            n = int(self.headers.get("Content-Length") or 0)
            return self.rfile.read(n) if n > 0 else b""

        def do_GET(self):
            if not self._check_auth():
                return
            parsed = urllib.parse.urlparse(self.path)
            if parsed.path == "/v0/sandboxes":
                with lock:
                    items = list(state["sandboxes"].values())
                self._send_json(200, items)
                return
            if parsed.path.startswith("/v0/sandboxes/"):
                name = urllib.parse.unquote(parsed.path[len("/v0/sandboxes/"):])
                with lock:
                    box = state["sandboxes"].get(name)
                if not box:
                    self._send_json(404, {"code": "SANDBOX_NOT_FOUND", "message": "not found"})
                    return
                self._send_json(200, box)
                return
            if "/runtime/" in parsed.path and "/filesystem/" in parsed.path:
                _, rest = parsed.path.split("/filesystem/", 1)
                fpath = "/" + urllib.parse.unquote(rest)
                with lock:
                    raw = state["files"].get(fpath)
                if raw is None:
                    self._send_json(404, {"code": "NOT_FOUND", "message": "file missing"})
                    return
                self.send_response(200)
                self.send_header("Content-Type", "application/octet-stream")
                self.send_header("Content-Length", str(len(raw)))
                self.end_headers()
                self.wfile.write(raw)
                return
            self._send_json(404, {"message": "unknown"})

        def do_POST(self):
            if not self._check_auth():
                return
            parsed = urllib.parse.urlparse(self.path)
            payload = json.loads(self._read_body().decode("utf-8") or "{}")
            if parsed.path == "/v0/sandboxes":
                with lock:
                    state["seq"] += 1
                    state["create_bodies"].append(payload)
                    meta = payload.get("metadata") or {}
                    name = meta.get("name") or f"sbx-{state['seq']}"
                    host, port = server.server_address
                    obj = {
                        "metadata": {
                            "name": name,
                            "labels": dict(meta.get("labels") or {}),
                            "url": f"http://{host}:{port}/runtime/{name}",
                        },
                        "status": "DEPLOYED",
                    }
                    state["sandboxes"][name] = obj
                self._send_json(201, obj)
                return
            if parsed.path.endswith("/process"):
                with lock:
                    state["process_bodies"].append(payload)
                cmd = payload.get("command", "")
                self._send_json(200, {"exitCode": 0, "stdout": f"ran:{cmd}", "stderr": "", "status": "completed"})
                return
            self._send_json(404, {"message": "unknown"})

        def do_PUT(self):
            if not self._check_auth():
                return
            parsed = urllib.parse.urlparse(self.path)
            raw = self._read_body()
            if "/runtime/" in parsed.path and "/filesystem/" in parsed.path:
                _, rest = parsed.path.split("/filesystem/", 1)
                fpath = "/" + urllib.parse.unquote(rest)
                # 解析 multipart/form-data 中的 file 字段
                ctype = self.headers.get("Content-Type") or ""
                if "boundary=" in ctype:
                    boundary = ("--" + ctype.split("boundary=", 1)[1].split(";", 1)[0].strip()).encode("utf-8")
                    for part in raw.split(boundary):
                        if b'name="file"' in part and b"\r\n\r\n" in part:
                            file_bytes = part.split(b"\r\n\r\n", 1)[1].rsplit(b"\r\n", 1)[0]
                            with lock:
                                state["files"][fpath] = file_bytes
                            break
                self._send_json(200, {"path": fpath})
                return
            self._send_json(404, {"message": "unknown"})

        def do_DELETE(self):
            if not self._check_auth():
                return
            parsed = urllib.parse.urlparse(self.path)
            if parsed.path.startswith("/v0/sandboxes/"):
                name = urllib.parse.unquote(parsed.path[len("/v0/sandboxes/"):])
                with lock:
                    existed = state["sandboxes"].pop(name, None) is not None
                if not existed:
                    self._send_json(404, {"code": "SANDBOX_NOT_FOUND", "message": "missing"})
                    return
                self._send_json(200, {"deleted": True})
                return
            self._send_json(404, {"message": "unknown"})

    server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
    threading.Thread(target=server.serve_forever, daemon=True).start()
    host, port = server.server_address
    return server, f"http://{host}:{port}", state


class E2BCompatibleProviderTests(unittest.IsolatedAsyncioTestCase):
    async def test_novita_preset_forwarding_capability_degrade_and_ssrf(self):
        FakeSDK.reset()
        seen_create_kwargs = []

        class CompatibleFakeSDK(FakeSDK):
            @classmethod
            async def create(cls, template=None, timeout=None, metadata=None, lifecycle=None, domain=None, api_url=None, **opts):
                seen_create_kwargs.append({"domain": domain, "api_url": api_url, "metadata": metadata})
                return await super().create(template=template, timeout=timeout, metadata=metadata, lifecycle=lifecycle)

        provider = E2BCompatibleProvider(
            sdk_getter=lambda: CompatibleFakeSDK,
            query_getter=lambda: Query,
            state_getter=lambda: State,
        )

        # 未指定时默认套用 Novita AI 预设域名，并允许显式降级为无 Pause / 非原生 Python
        handle = await provider.create(
            api_key="novita_key",
            timeout=120,
            options={"native_code_interpreter": False, "pause_mode": "none", "work_dir": "/app"},
        )
        self.assertEqual(handle.provider_id, "e2b_compatible")
        self.assertEqual(handle.work_dir, "/app")
        self.assertFalse(handle.capabilities.native_code_interpreter)
        self.assertEqual(handle.capabilities.pause_mode, PauseMode.NONE)
        self.assertEqual(seen_create_kwargs[-1]["domain"], "us-phx-1.sandbox.novita.ai")

        # SSRF 防护：自定义内网域名/URL 默认拒绝
        with self.assertRaises(ValueError):
            await provider.create(api_key="k", timeout=60, options={"api_url": "http://127.0.0.1:8080"})
        with self.assertRaises(ValueError):
            await provider.create(api_key="k", timeout=60, options={"domain": "localhost:8080"})


class BlaxelProviderTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.server, self.base_url, self.state = _start_mock_blaxel_server()
        self.provider = BlaxelProvider(
            control_url=f"{self.base_url}/v0",
            runtime_url=f"{self.base_url}/runtime",
            allow_private_endpoint=True,
        )

    async def asyncTearDown(self):
        self.server.shutdown()
        self.server.server_close()

    async def test_lifecycle_multipart_files_process_and_error_classify(self):
        # 校验 `workspace:api_key` 复合密钥解析与连通性测活
        conn = await self.provider.test_connection(api_key="my-ws:bl_secret")
        self.assertTrue(conn["ok"])
        self.assertEqual(conn["provider_id"], "blaxel")

        handle = await self.provider.create(
            api_key="my-ws:bl_secret",
            timeout=180,
            metadata={"plugin": "astrbot_plugin_e2b_sandbox", "request_id": "abc123"},
        )
        self.assertEqual(handle.work_dir, "/blaxel")
        self.assertEqual(handle.upload_dir, "/blaxel/uploads")

        payload = self.state["create_bodies"][-1]
        self.assertEqual(payload["spec"]["runtime"]["image"], "blaxel/base-image:latest")
        self.assertEqual(payload["spec"]["runtime"]["memory"], 4096)

        cmd_res = await handle.run_command("echo hi", timeout=25)
        self.assertEqual(cmd_res.exit_code, 0)
        self.assertIn("ran:echo hi", cmd_res.stdout)
        self.assertEqual(self.state["process_bodies"][-1]["timeout"], 25)
        self.assertTrue(self.state["process_bodies"][-1]["waitForCompletion"])

        # Multipart 二进制读写往返一致性
        sample = b"\x89PNG\r\n\x1a\n\x00\x01binary"
        await handle.write_bytes("/blaxel/test.png", sample)
        self.assertEqual(await handle.read_bytes("/blaxel/test.png"), sample)

        # pause / list_instances / get_info / kill
        # 真实控制面无法从 DEPLOYED 区分活动和自动待机。
        self.assertEqual((await handle.pause())["state"], "idle")
        listed, _ = await self.provider.list_instances(api_key="my-ws:bl_secret")
        self.assertEqual(listed[0].state, "deployed")
        self.state["sandboxes"][handle.sandbox_id]["status"] = "RUNNING"
        with self.assertRaisesRegex(RuntimeError, "not been confirmed"):
            await handle.pause()
        self.state["sandboxes"][handle.sandbox_id]["status"] = "STANDBY"
        pause_info = await handle.pause()
        self.assertEqual(pause_info["state"], "paused")
        listed, complete = await self.provider.list_instances(
            api_key="my-ws:bl_secret", metadata={"request_id": "abc123"},
        )
        self.assertTrue(complete)
        self.assertEqual([item.sandbox_id for item in listed], [handle.sandbox_id])

        await self.provider.kill_by_id(api_key="my-ws:bl_secret", sandbox_id=handle.sandbox_id)
        self.assertIsNone(await self.provider.get_info(api_key="my-ws:bl_secret", sandbox_id=handle.sandbox_id))

        # 错误分类 & SSRF 默认禁止私有地址
        self.assertEqual(self.provider.classify_error(BlaxelAPIError(401, "u")), ProviderErrorKind.AUTH)
        self.assertEqual(self.provider.classify_error(BlaxelAPIError(402, "q")), ProviderErrorKind.QUOTA_EXHAUSTED)
        self.assertEqual(self.provider.classify_error(BlaxelAPIError(404, "n")), ProviderErrorKind.NOT_FOUND)
        self.assertEqual(self.provider.classify_error(BlaxelAPIError(429, "r")), ProviderErrorKind.RATE_LIMITED)
        strict_bl = BlaxelProvider(control_url="http://127.0.0.1:9999/v0")
        with self.assertRaises(ValueError):
            await strict_bl.test_connection(api_key="my-ws:bl_secret")


class FreestyleQuotaAndRegistryTests(unittest.IsolatedAsyncioTestCase):
    async def test_freestyle_query_quota_and_metadata_normalize(self):
        provider = FreestyleProvider()
        self.assertTrue(provider.capabilities.quota_query)
        self.assertEqual(provider.normalize_metadata({"a": "x" * 70}), {"a": "x" * 63})

        async def fake_request(method, path, **kwargs):
            return {"totalCount": 5, "runningCount": 2, "startingCount": 1, "pausingCount": 0, "pausedCount": 2}

        with patch.object(provider, "_request_json", fake_request):
            quota = await provider.query_quota(api_key="k")
        self.assertEqual(
            quota,
            {"source": "fleet_counts", "running_count": 3, "paused_count": 2, "saved_count": 5},
        )

    def test_registry_extension_approval_security_and_unload(self):
        class GoodCustomProvider(SandboxProvider):
            provider_id = "custom_ok"
            display_name = "Custom OK"
            api_version = "1"
            @property
            def capabilities(self): return CapabilityFlags()
            def classify_error(self, exc): return ProviderErrorKind.UNKNOWN
            async def create(self, **kw): raise NotImplementedError
            async def connect(self, **kw): raise NotImplementedError
            async def pause_by_id(self, **kw): raise NotImplementedError
            async def kill_by_id(self, **kw): raise NotImplementedError
            async def get_info(self, **kw): return None
            async def list_instances(self, **kw): return [], True

        class HijackBuiltinProvider(GoodCustomProvider):
            provider_id = "freestyle"

        class BadVersionProvider(GoodCustomProvider):
            provider_id = "bad_ver"
            api_version = "2"

        load_calls = []

        class FakeEP:
            def __init__(self, name, value, pkg, ver, factory):
                self.name = name
                self.value = value
                self.dist = types.SimpleNamespace(name=pkg, version=ver)
                self._factory = factory
            def load(self):
                load_calls.append(self.name)
                return self._factory

        eps = [
            FakeEP("ext_good", "pkg:Good", "pkg-good", "0.1.0", GoodCustomProvider),
            FakeEP("ext_hijack", "pkg:Hijack", "pkg-bad", "0.1.0", HijackBuiltinProvider),
            FakeEP("ext_ver", "pkg:Ver", "pkg-ver", "0.2.0", BadVersionProvider),
        ]

        reg = ProviderRegistry()
        reg.register(FreestyleProvider())

        with patch.object(ProviderRegistry, "_iter_entry_points", staticmethod(lambda group: eps)):
            # 1) 未审核时仅发现元数据，绝不触发 ep.load()
            discovered = reg.list_extensions(approved_names=set())
            self.assertEqual(len(discovered), 3)
            self.assertEqual(load_calls, [])
            self.assertTrue(all(not item["approved"] and not item["loaded"] for item in discovered))

            # 2) 审核通过 ext_good、ext_hijack、ext_ver：仅合法的 pkg-good:ext_good 被注册，其余隔离报错
            res = reg.sync_approved_extensions({"ext_good", "ext_hijack", "ext_ver"})
            self.assertEqual(res["loaded"], ["pkg-good:ext_good"])
            self.assertCountEqual(res["failed"], ["pkg-bad:ext_hijack", "pkg-ver:ext_ver"])
            self.assertIsNotNone(reg.get("custom_ok"))
            self.assertIsInstance(reg.get("freestyle"), FreestyleProvider)

            # 3) 取消审核 ext_good 后自动卸载
            res2 = reg.sync_approved_extensions(set())
            self.assertEqual(res2["unloaded"], ["pkg-good:ext_good"])
            self.assertIsNone(reg.get("custom_ok"))

            # 4) 按 package:entry_point 精确授权时，同名包伪造不会命中
            spoof = FakeEP("ext_good", "evil:Good", "pkg-evil", "9.9.9", HijackBuiltinProvider)
            with patch.object(ProviderRegistry, "_iter_entry_points", staticmethod(lambda group: [eps[0], spoof])):
                res3 = reg.sync_approved_extensions({"pkg-good:ext_good"})
                self.assertEqual(res3["loaded"], ["pkg-good:ext_good"])
                self.assertEqual(res3["failed"], [])
                listed = reg.list_extensions(approved_names={"pkg-good:ext_good"})
                approved_pkgs = [item["package"] for item in listed if item["approved"]]
                self.assertEqual(approved_pkgs, ["pkg-good"])

    async def test_ssrf_blocks_private_domains_and_urls_unless_allowed(self):
        e2b = E2BProvider(sdk_getter=lambda: None, query_getter=lambda: None, state_getter=lambda: None)
        with self.assertRaises(ValueError):
            e2b._endpoint_kwargs({"domain": "169.254.169.254"})
        with self.assertRaises(ValueError):
            e2b._endpoint_kwargs({"api_url": "http://127.0.0.1:8080"})
        self.assertEqual(
            e2b._endpoint_kwargs({"domain": "169.254.169.254", "allow_private_endpoint": True})["domain"],
            "169.254.169.254",
        )

        compat = E2BCompatibleProvider(sdk_getter=lambda: None, query_getter=lambda: None, state_getter=lambda: None)
        with self.assertRaises(ValueError):
            compat.resolve_options({"domain": "172.16.0.1"})
        with self.assertRaises(ValueError):
            compat.resolve_options({"api_url": "http://127.0.0.1:9000"})
        self.assertEqual(
            compat.resolve_options({"domain": "172.16.0.1", "allow_private_endpoint": True})["domain"],
            "172.16.0.1",
        )

        strict_fs = FreestyleProvider(base_url="http://169.254.169.254")
        with self.assertRaises(ValueError):
            await strict_fs.test_connection(api_key="fs_test")

    def test_main_sync_extensions_handles_dict_result_cleanly(self):
        fake_self = types.SimpleNamespace(
            config={"approved_extensions": ["pkg-bad:ext_fail"]},
            _usage=types.SimpleNamespace(setting=lambda k, default="": ""),
            _providers=types.SimpleNamespace(
                _extension_errors={"pkg-bad:ext_fail": "ValueError: boom"},
                sync_approved_extensions=lambda keys: {"loaded": [], "unloaded": [], "failed": ["pkg-bad:ext_fail"]},
            ),
            _approved_extension_keys=lambda: ["pkg-bad:ext_fail"],
        )
        main_mod.Main._sync_extensions(fake_self)
