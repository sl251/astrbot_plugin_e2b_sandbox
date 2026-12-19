"""Phase 1 测试套件：托管 Python Worker、Freestyle 纯 REST Provider、E2E 全链路与 PoC 冒烟验证。"""

import base64
import hashlib
import importlib.util
import json
import os
import posixpath
import shlex
import tempfile
import threading
import types
import unittest
import urllib.error
import urllib.parse
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from unittest.mock import patch

from helpers import Event, TestDirectory, load_main

main_mod = load_main()

import sandbox_plugin_test.media_handler as media_handler
from sandbox_plugin_test.providers import (
    FreestyleAPIError,
    FreestyleProvider,
    PauseMode,
    ProviderErrorKind,
    SandboxHandle,
)
from sandbox_plugin_test.python_worker import (
    RESULT_BEGIN_MARKER,
    RESULT_END_MARKER,
    WORKER_CLIENT_PATH,
    WORKER_CLIENT_SCRIPT,
    WORKER_SERVER_PATH,
    WORKER_SERVER_SCRIPT,
    ManagedPythonWorker,
    WorkerDisplayResult,
    execute_in_namespace,
)

_TINY_PNG_B64 = (
    "iVBORw0KGgoAAAANSUhEUgAAAAEAAAABCAQAAAC1HAwCAAAAC0lEQVR42mNk"
    "+A8AAQUBAScY42YAAAAASUVORK5CYII="
)


class _InMemoryWorkerHandle(SandboxHandle):
    """用于纯本地单元测试 ManagedPythonWorker 状态机与脚本部署行为的假句柄。"""

    def __init__(self, sandbox_id: str = "worker-box-1"):
        self.sandbox_id = sandbox_id
        self.provider_id = "freestyle"
        self.work_dir = "/root/workspace"
        self.upload_dir = "/root/workspace/uploads"
        self.files: dict[str, bytes] = {}
        self.commands: list[str] = []
        self.namespace: dict = {"__name__": "__main__"}
        self.pid: int = 1001
        self.next_restarted: bool = False
        self.force_timed_out: bool = False
        self.fail_missing_client_once: bool = False

    async def write_bytes(self, remote_path: str, content: bytes) -> None:
        self.files[remote_path] = bytes(content)

    async def read_bytes(self, remote_path: str, timeout: int = 30) -> bytes:
        return self.files[remote_path]

    async def run_command(self, command: str, timeout: int = 60):
        self.commands.append(command)
        parts = shlex.split(command)
        req_path = parts[2]
        if self.fail_missing_client_once:
            self.fail_missing_client_once = False
            self.files.pop(WORKER_CLIENT_PATH, None)
            self.files.pop(req_path, None)
            return types.SimpleNamespace(
                stdout="",
                stderr=f"python3: can't open file '{WORKER_CLIENT_PATH}': [Errno 2] No such file or directory",
                exit_code=2,
            )

        req_data = json.loads(self.files.pop(req_path).decode("utf-8"))
        if self.force_timed_out:
            self.force_timed_out = False
            envelope = {
                "stdout": "",
                "stderr": "",
                "text": "",
                "results": [],
                "error": "Execution timed out",
                "timed_out": True,
                "restarted": True,
                "pid": self.pid,
            }
        else:
            resp = execute_in_namespace(req_data["code"], self.namespace)
            resp["pid"] = self.pid
            resp["restarted"] = self.next_restarted
            self.next_restarted = False
            envelope = resp

        return types.SimpleNamespace(
            stdout=RESULT_BEGIN_MARKER + json.dumps(envelope, ensure_ascii=False) + RESULT_END_MARKER,
            stderr="",
            exit_code=0,
        )


class _MockFreestyleState:
    """Thread-safe 的 Freestyle `/v5/vms` 模拟云端状态存储，支持真实 Python 命名空间与工作区文件映射。"""

    def __init__(self, valid_api_key: str = "fs_test_key"):
        self.valid_api_key = valid_api_key
        self.lock = threading.Lock()
        self.seq = 0
        self.vms: dict[str, dict] = {}
        self.uploads: dict[str, dict] = {}
        self.create_payloads: list[dict] = []
        self.patch_payloads: list[dict] = []
        self.exec_requests: list[tuple[str, dict]] = []
        self.exec_commands: list[tuple[str, str]] = []
        self.forced_status: dict[str, int] = {}
        self.abort_chunk_on_offset: int | None = None
        self.deleted_uploads: list[str] = []
        self.temp_dirs: list[tempfile.TemporaryDirectory] = []

    def close(self):
        for tmp in self.temp_dirs:
            tmp.cleanup()
        self.temp_dirs.clear()

    def _vm_dir_map(self, vm: dict, virtual_path: str) -> Path | None:
        norm = posixpath.normpath(virtual_path)
        prefix = "/root/workspace"
        if norm == prefix:
            return Path(vm["temp_dir"])
        if norm.startswith(prefix + "/"):
            rel = norm[len(prefix) + 1 :]
            return Path(vm["temp_dir"]) / Path(*rel.split("/"))
        return None

    def write_vm_file(self, vm_id: str, virtual_path: str, content: bytes):
        with self.lock:
            vm = self.vms[vm_id]
            vm["files"][virtual_path] = content
            mapped = self._vm_dir_map(vm, virtual_path)
            if mapped is not None:
                mapped.parent.mkdir(parents=True, exist_ok=True)
                mapped.write_bytes(content)

    def read_vm_file(self, vm_id: str, virtual_path: str) -> bytes | None:
        with self.lock:
            vm = self.vms[vm_id]
            mapped = self._vm_dir_map(vm, virtual_path)
            if mapped is not None and mapped.is_file():
                return mapped.read_bytes()
            return vm["files"].get(virtual_path)

    def list_workspace_files(self, vm_id: str) -> list[tuple[str, int, float]]:
        with self.lock:
            vm = self.vms[vm_id]
            root = Path(vm["temp_dir"])
            entries = []
            if root.exists():
                for path in root.rglob("*"):
                    if not path.is_file():
                        continue
                    rel = path.relative_to(root).as_posix()
                    # 模拟 `find -maxdepth 3 -not -path '*/.*'`
                    if any(part.startswith(".") for part in rel.split("/")):
                        continue
                    if len(rel.split("/")) > 3:
                        continue
                    stat = path.stat()
                    entries.append((f"/root/workspace/{rel}", stat.st_size, stat.st_mtime))
            return entries

    def exec_vm_command(self, vm_id: str, command: str) -> dict:
        with self.lock:
            vm = self.vms[vm_id]
            self.exec_commands.append((vm_id, command))

        if command.startswith("mkdir -p "):
            raw_dir = shlex.split(command)[2]
            with self.lock:
                mapped = self._vm_dir_map(vm, raw_dir)
                if mapped is not None:
                    mapped.mkdir(parents=True, exist_ok=True)
            return {"stdout": "", "stderr": "", "statusCode": 0}

        if command.startswith("find "):
            lines = [
                f"{path}\t{size}\t{mtime}"
                for path, size, mtime in self.list_workspace_files(vm_id)
            ]
            return {"stdout": "\n".join(lines), "stderr": "", "statusCode": 0}

        if "python3 " in command and WORKER_CLIENT_PATH in command:
            parts = shlex.split(command)
            req_path = parts[2]
            raw_req = self.read_vm_file(vm_id, req_path)
            if raw_req is None:
                return {"stdout": "", "stderr": f"Missing request {req_path}", "statusCode": 2}
            req_data = json.loads(raw_req.decode("utf-8"))
            with self.lock:
                vm["files"].pop(req_path, None)
                ns = vm["namespace"]
                root = vm["temp_dir"]
                real_open = open

                def _sandbox_open(file, *args, **kwargs):
                    if isinstance(file, str):
                        norm = posixpath.normpath(file)
                        if norm == "/root/workspace" or norm.startswith("/root/workspace/"):
                            rel = norm[len("/root/workspace") :].lstrip("/")
                            target = os.path.join(root, *rel.split("/")) if rel else root
                            os.makedirs(os.path.dirname(target), exist_ok=True)
                            return real_open(target, *args, **kwargs)
                    return real_open(file, *args, **kwargs)

                ns["open"] = _sandbox_open
                restarted = not vm["worker_started"]
                vm["worker_started"] = True
                prev_cwd = os.getcwd()
                try:
                    resp = execute_in_namespace(req_data["code"], ns, work_dir=root)
                finally:
                    try:
                        os.chdir(prev_cwd)
                    except OSError:
                        pass
                resp["pid"] = vm["worker_pid"]
                resp["restarted"] = restarted
            return {
                "stdout": RESULT_BEGIN_MARKER + json.dumps(resp, ensure_ascii=False) + RESULT_END_MARKER,
                "stderr": "",
                "statusCode": 0,
            }

        return {"stdout": "", "stderr": "", "statusCode": 0}


def _start_mock_freestyle_server(valid_api_key: str = "fs_test_key"):
    state = _MockFreestyleState(valid_api_key=valid_api_key)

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

        def _send_bytes(self, code: int, data: bytes):
            self.send_response(code)
            self.send_header("Content-Type", "application/octet-stream")
            self.send_header("Content-Length", str(len(data)))
            self.end_headers()
            self.wfile.write(data)

        def _read_body(self) -> bytes:
            length = int(self.headers.get("Content-Length") or 0)
            return self.rfile.read(length) if length > 0 else b""

        def _check_auth(self) -> bool:
            auth = self.headers.get("Authorization") or ""
            if auth != f"Bearer {state.valid_api_key}":
                self._send_json(401, {"error": "Unauthorized"})
                return False
            return True

        def _check_forced_error(self, route_key: str) -> bool:
            code = state.forced_status.pop(route_key, None)
            if code is not None:
                self._send_json(code, {"error": f"Forced {code}", "message": "insufficient credit" if code == 402 else "forced"})
                return True
            return False

        def do_GET(self):
            if not self._check_auth():
                return
            parsed = urllib.parse.urlparse(self.path)
            if self._check_forced_error(f"GET {parsed.path}"):
                return
            if parsed.path == "/v5/vms":
                qs = urllib.parse.parse_qs(parsed.query)
                limit = int((qs.get("limit") or ["200"])[0])
                offset = int((qs.get("offset") or ["0"])[0])
                raw_meta = (qs.get("metadata") or [""])[0]
                meta_filters = {}
                if raw_meta:
                    for pair in raw_meta.split(","):
                        if ":" in pair:
                            k, v = pair.split(":", 1)
                            meta_filters[k] = v
                with state.lock:
                    all_vms = [
                        {"id": vm_id, "state": vm["state"], "metadata": vm["metadata"]}
                        for vm_id, vm in state.vms.items()
                        if all(vm["metadata"].get(k) == v for k, v in meta_filters.items())
                    ]
                page = all_vms[offset:offset + limit]
                self._send_json(200, {"vms": page, "totalCount": len(all_vms)})
                return

            parts = parsed.path.strip("/").split("/")
            if len(parts) == 3 and parts[:2] == ["v5", "vms"]:
                vm_id = urllib.parse.unquote(parts[2])
                with state.lock:
                    vm = state.vms.get(vm_id)
                if not vm:
                    self._send_json(404, {"error": "VM not found"})
                    return
                self._send_json(200, {"id": vm_id, "state": vm["state"], "metadata": vm["metadata"]})
                return

            if len(parts) == 5 and parts[:2] == ["v5", "vms"] and parts[3:] == ["fs", "read"]:
                vm_id = urllib.parse.unquote(parts[2])
                qs = urllib.parse.parse_qs(parsed.query)
                file_path = (qs.get("path") or [""])[0]
                if vm_id not in state.vms:
                    self._send_json(404, {"error": "VM not found"})
                    return
                data = state.read_vm_file(vm_id, file_path)
                if data is None:
                    self._send_json(404, {"error": "File not found"})
                    return
                self._send_bytes(200, data)
                return

            self._send_json(404, {"error": "Unknown endpoint"})

        def do_POST(self):
            if not self._check_auth():
                return
            parsed = urllib.parse.urlparse(self.path)
            raw_body = self._read_body()
            payload = json.loads(raw_body.decode("utf-8")) if raw_body else {}
            if self._check_forced_error(f"POST {parsed.path}"):
                return

            parts = parsed.path.strip("/").split("/")
            if parsed.path == "/v5/vms":
                tmp = tempfile.TemporaryDirectory()
                with state.lock:
                    state.seq += 1
                    vm_id = f"fs-vm-{state.seq}"
                    state.temp_dirs.append(tmp)
                    state.create_payloads.append(payload)
                    state.vms[vm_id] = {
                        "id": vm_id,
                        "state": "running",
                        "metadata": dict(payload.get("metadata") or {}),
                        "files": {},
                        "temp_dir": tmp.name,
                        "namespace": {"__name__": "__main__"},
                        "worker_pid": 5000 + state.seq,
                        "worker_started": False,
                    }
                self._send_json(201, {"id": vm_id, "state": "running"})
                return

            if len(parts) == 4 and parts[:2] == ["v5", "vms"]:
                vm_id = urllib.parse.unquote(parts[2])
                action = parts[3]
                if vm_id not in state.vms:
                    self._send_json(404, {"error": "VM not found"})
                    return
                if action == "exec-await":
                    with state.lock:
                        state.exec_requests.append((vm_id, dict(payload)))
                    res = state.exec_vm_command(vm_id, payload.get("command", ""))
                    self._send_json(200, res)
                    return
                if action == "pause":
                    with state.lock:
                        state.vms[vm_id]["state"] = "paused"
                    self._send_json(200, {"id": vm_id, "state": "paused"})
                    return
                if action == "start":
                    with state.lock:
                        state.vms[vm_id]["state"] = "running"
                    self._send_json(200, {"id": vm_id, "state": "running"})
                    return

            if len(parts) == 5 and parts[:2] == ["v5", "vms"] and parts[3:] == ["fs", "mkdir"]:
                vm_id = urllib.parse.unquote(parts[2])
                if vm_id not in state.vms:
                    self._send_json(404, {"error": "VM not found"})
                    return
                with state.lock:
                    mapped = state._vm_dir_map(state.vms[vm_id], payload.get("path", ""))
                    if mapped is not None:
                        mapped.mkdir(parents=True, exist_ok=True)
                self.send_response(204)
                self.end_headers()
                return

            if len(parts) == 5 and parts[:2] == ["v5", "vms"] and parts[3:] == ["fs", "uploads"]:
                vm_id = urllib.parse.unquote(parts[2])
                if vm_id not in state.vms:
                    self._send_json(404, {"error": "VM not found"})
                    return
                with state.lock:
                    state.seq += 1
                    upload_id = f"up-{state.seq}"
                    state.uploads[upload_id] = {
                        "vm_id": vm_id,
                        "path": payload["path"],
                        "size": int(payload["size"]),
                        "sha256": payload["sha256"],
                        "buf": bytearray(),
                    }
                self._send_json(200, {"uploadId": upload_id, "receivedBytes": 0})
                return

            if len(parts) == 7 and parts[:2] == ["v5", "vms"] and parts[3:5] == ["fs", "uploads"] and parts[6] == "commit":
                vm_id = urllib.parse.unquote(parts[2])
                upload_id = urllib.parse.unquote(parts[5])
                with state.lock:
                    up = state.uploads.pop(upload_id, None)
                if not up or up["vm_id"] != vm_id:
                    self._send_json(404, {"error": "Upload session not found"})
                    return
                raw = bytes(up["buf"])
                if len(raw) != up["size"] or hashlib.sha256(raw).hexdigest() != up["sha256"]:
                    self._send_json(400, {"error": "Checksum or size mismatch"})
                    return
                state.write_vm_file(vm_id, up["path"], raw)
                self.send_response(204)
                self.end_headers()
                return

            self._send_json(404, {"error": "Unknown endpoint"})

        def do_PATCH(self):
            if not self._check_auth():
                return
            parsed = urllib.parse.urlparse(self.path)
            raw_body = self._read_body()
            payload = json.loads(raw_body.decode("utf-8")) if raw_body else {}
            parts = parsed.path.strip("/").split("/")
            if len(parts) == 3 and parts[:2] == ["v5", "vms"]:
                vm_id = urllib.parse.unquote(parts[2])
                with state.lock:
                    vm = state.vms.get(vm_id)
                    if vm is None:
                        self._send_json(404, {"error": "VM not found"})
                        return
                    state.patch_payloads.append(payload)
                    vm["maxRunSeconds"] = payload.get("maxRunSeconds")
                self._send_json(200, {"id": vm_id, "state": vm["state"], "metadata": vm["metadata"]})
                return
            self._send_json(404, {"error": "Unknown endpoint"})

        def do_PUT(self):
            if not self._check_auth():
                return
            parsed = urllib.parse.urlparse(self.path)
            raw_body = self._read_body()
            parts = parsed.path.strip("/").split("/")

            if len(parts) == 5 and parts[:2] == ["v5", "vms"] and parts[3:] == ["fs", "write"]:
                vm_id = urllib.parse.unquote(parts[2])
                qs = urllib.parse.parse_qs(parsed.query)
                file_path = (qs.get("path") or [""])[0]
                expected_sha = (qs.get("sha256") or [""])[0]
                if vm_id not in state.vms:
                    self._send_json(404, {"error": "VM not found"})
                    return
                if expected_sha and hashlib.sha256(raw_body).hexdigest() != expected_sha:
                    self._send_json(400, {"error": "SHA256 mismatch"})
                    return
                state.write_vm_file(vm_id, file_path, raw_body)
                self._send_json(200, {"ok": True})
                return

            if len(parts) == 6 and parts[:2] == ["v5", "vms"] and parts[3:5] == ["fs", "uploads"]:
                vm_id = urllib.parse.unquote(parts[2])
                upload_id = urllib.parse.unquote(parts[5])
                qs = urllib.parse.parse_qs(parsed.query)
                if "offset" not in qs:
                    self._send_json(400, {"code": "BAD_REQUEST", "message": "Missing offset query param"})
                    return
                offset = int(qs["offset"][0])
                if state.abort_chunk_on_offset is not None and offset >= state.abort_chunk_on_offset:
                    self._send_json(500, {"error": "Simulated chunk failure"})
                    return
                with state.lock:
                    up = state.uploads.get(upload_id)
                    if not up or up["vm_id"] != vm_id:
                        self._send_json(404, {"error": "Upload session not found"})
                        return
                    up["buf"][offset:offset + len(raw_body)] = raw_body
                    received = len(up["buf"])
                self._send_json(200, {"receivedBytes": received})
                return

            self._send_json(404, {"error": "Unknown endpoint"})

        def do_DELETE(self):
            if not self._check_auth():
                return
            parsed = urllib.parse.urlparse(self.path)
            parts = parsed.path.strip("/").split("/")
            if len(parts) == 3 and parts[:2] == ["v5", "vms"]:
                vm_id = urllib.parse.unquote(parts[2])
                with state.lock:
                    existed = state.vms.pop(vm_id, None) is not None
                if not existed:
                    self._send_json(404, {"error": "VM not found"})
                    return
                self._send_json(200, {"deleted": True})
                return

            if len(parts) == 6 and parts[:2] == ["v5", "vms"] and parts[3:5] == ["fs", "uploads"]:
                upload_id = urllib.parse.unquote(parts[5])
                with state.lock:
                    state.uploads.pop(upload_id, None)
                    state.deleted_uploads.append(upload_id)
                self._send_json(200, {"deleted": True})
                return

            self._send_json(404, {"error": "Unknown endpoint"})

    server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    host, port = server.server_address
    return server, f"http://{host}:{port}", state


class NamespaceExecutionTests(unittest.TestCase):
    def test_persistent_namespace_expression_display_exception_and_exit(self):
        ns = {}
        r1 = execute_in_namespace("x = 10\ny = 32\nprint('ok')", ns)
        self.assertEqual(r1["stdout"], "ok\n")
        self.assertEqual(r1["text"], "")
        self.assertIsNone(r1["error"])

        r2 = execute_in_namespace("display({'image/png': 'ZmFrZQ=='}, raw=True)\nx + y", ns)
        self.assertEqual(r2["text"], "42")
        self.assertEqual(r2["results"], [{"png": "ZmFrZQ=="}])
        self.assertIsNone(r2["error"])

        r3 = execute_in_namespace("1 / 0", ns)
        self.assertIn("ZeroDivisionError", r3["error"])

        # sys.exit(0) 与非零退出码均不能直接杀掉宿主/常驻 Worker 进程
        r4 = execute_in_namespace("import sys\nsys.exit(0)", ns)
        self.assertIsNone(r4["error"])
        r5 = execute_in_namespace("import sys\nsys.exit(3)", ns)
        self.assertEqual(r5["error"], "SystemExit: 3")


class ManagedPythonWorkerTests(unittest.IsolatedAsyncioTestCase):
    def test_embedded_scripts_compile_and_display_wrapper_fields(self):
        compile(WORKER_SERVER_SCRIPT, WORKER_SERVER_PATH, "exec")
        compile(WORKER_CLIENT_SCRIPT, WORKER_CLIENT_PATH, "exec")
        wrapped = WorkerDisplayResult({"png": "abc", "text": "txt"})
        self.assertEqual(wrapped.png, "abc")
        self.assertEqual(wrapped.text, "txt")

    async def test_deploy_reuse_redeploy_pid_change_and_timeout(self):
        worker = ManagedPythonWorker()
        handle = _InMemoryWorkerHandle()
        seen_out = []
        seen_res = []

        # 首次执行会部署服务端与客户端脚本
        res1, pid1 = await worker.execute(
            handle,
            "val = 21\nprint('hello')",
            timeout=20,
            on_stdout=lambda msg: seen_out.append(msg.line),
            on_result=lambda item: seen_res.append(item),
            known_pid=None,
        )
        self.assertIn(WORKER_SERVER_PATH, handle.files)
        self.assertIn(WORKER_CLIENT_PATH, handle.files)
        self.assertEqual(pid1, 1001)
        self.assertFalse(res1.variables_reset)
        self.assertEqual(seen_out, ["hello\n"])

        # 二次执行复用已部署标记，不重复写 SERVER/CLIENT 脚本
        write_paths = []
        orig_write = handle.write_bytes

        async def record_write(path, content):
            write_paths.append(path)
            await orig_write(path, content)

        handle.write_bytes = record_write
        res2, pid2 = await worker.execute(handle, "val * 2", timeout=20, known_pid=pid1)
        self.assertEqual(res2.text, "42")
        self.assertEqual(pid2, 1001)
        self.assertFalse(res2.variables_reset)
        self.assertNotIn(WORKER_SERVER_PATH, write_paths)
        self.assertNotIn(WORKER_CLIENT_PATH, write_paths)

        # 客户端脚本丢失时自动重部署并重试成功
        handle.fail_missing_client_once = True
        res3, _ = await worker.execute(handle, "val + 1", timeout=20, known_pid=pid2)
        self.assertEqual(res3.text, "22")
        self.assertIn(WORKER_CLIENT_PATH, write_paths)

        # PID 变更触发 variables_reset=True
        handle.pid = 2002
        res4, pid4 = await worker.execute(handle, "1 + 1", timeout=20, known_pid=pid2)
        self.assertEqual(pid4, 2002)
        self.assertTrue(res4.variables_reset)

        # 超时信封应转换为 TimeoutError
        handle.force_timed_out = True
        with self.assertRaises(TimeoutError):
            await worker.execute(handle, "while True: pass", timeout=5, known_pid=pid4)

        # invalidate 之后再次执行应重新部署脚本
        write_paths.clear()
        worker.invalidate(handle.sandbox_id)
        await worker.execute(handle, "1", timeout=20, known_pid=pid4)
        self.assertIn(WORKER_SERVER_PATH, write_paths)
        self.assertIn(WORKER_CLIENT_PATH, write_paths)

    async def test_per_sandbox_serialization_and_cross_sandbox_concurrency(self):
        import asyncio

        worker = ManagedPythonWorker()
        box_a = _InMemoryWorkerHandle("box-a")
        box_b = _InMemoryWorkerHandle("box-b")
        active_per_box: dict[str, int] = {"box-a": 0, "box-b": 0}
        max_active_per_box: dict[str, int] = {"box-a": 0, "box-b": 0}
        cross_box_overlap = False

        def make_slow_runner(box, delay):
            orig = box.run_command

            async def slow_run(cmd, timeout=60):
                nonlocal cross_box_overlap
                active_per_box[box.sandbox_id] += 1
                max_active_per_box[box.sandbox_id] = max(
                    max_active_per_box[box.sandbox_id], active_per_box[box.sandbox_id]
                )
                if active_per_box["box-a"] > 0 and active_per_box["box-b"] > 0:
                    cross_box_overlap = True
                try:
                    await asyncio.sleep(delay)
                    return await orig(cmd, timeout=timeout)
                finally:
                    active_per_box[box.sandbox_id] -= 1

            return slow_run

        box_a.run_command = make_slow_runner(box_a, 0.05)
        box_b.run_command = make_slow_runner(box_b, 0.05)

        r1, r2, r3 = await asyncio.gather(
            worker.execute(box_a, "x = 1\nx", timeout=20),
            worker.execute(box_a, "x + 1", timeout=20),
            worker.execute(box_b, "y = 99\ny", timeout=20),
        )
        self.assertEqual(max_active_per_box["box-a"], 1)
        self.assertTrue(cross_box_overlap)
        self.assertEqual(r1[0].text, "1")
        self.assertEqual(r2[0].text, "2")
        self.assertEqual(r3[0].text, "99")
        self.assertNotIn("x", box_b.namespace)


class FreestyleProviderTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.server, self.base_url, self.state = _start_mock_freestyle_server()
        self.provider = FreestyleProvider(base_url=self.base_url, allow_private_endpoint=True)

    async def asyncTearDown(self):
        self.server.shutdown()
        self.server.server_close()
        self.state.close()

    async def test_lifecycle_files_chunked_upload_and_error_classification(self):
        conn = await self.provider.test_connection(api_key="fs_test_key")
        self.assertTrue(conn["ok"])
        self.assertEqual(conn["provider_id"], "freestyle")

        handle = await self.provider.create(
            api_key="fs_test_key",
            timeout=120,
            metadata={"purpose": "unit"},
        )
        self.assertEqual(handle.work_dir, "/root/workspace")
        self.assertEqual(handle.upload_dir, "/root/workspace/uploads")
        created_payload = self.state.create_payloads[-1]
        self.assertNotIn("snapshotId", created_payload)
        self.assertNotIn("ttlSeconds", created_payload)
        self.assertNotIn("autoDeleteSeconds", created_payload)
        self.assertEqual(created_payload["maxRunSeconds"], 120)
        self.assertEqual(
            created_payload["firewall"],
            {"rules": [{"action": "allow", "source": {}, "destination": {"public": True}}]},
        )

        # exec-await 应使用 linuxUser="root" 且钳制 timeoutMs <= 300000
        cmd_res = await handle.run_command("echo ok", timeout=999)
        self.assertEqual(cmd_res.exit_code, 0)
        self.assertFalse(cmd_res.timed_out)
        self.assertEqual(self.state.exec_requests[-1][1]["linuxUser"], "root")
        self.assertEqual(self.state.exec_requests[-1][1]["timeoutMs"], 300000)

        # set_timeout 调用 PATCH /v5/vms/{id}
        self.assertTrue(await handle.set_timeout(240))
        self.assertEqual(self.state.patch_payloads[-1]["maxRunSeconds"], 240)

        # 小文件读写（校验 SHA-256）
        small = b"hello freestyle"
        await handle.write_bytes("/root/workspace/a.txt", small)
        self.assertEqual(await handle.read_bytes("/root/workspace/a.txt"), small)

        # 超过 4 MiB 分片断点上传与提交（使用 query ?offset=...）
        large = os.urandom(4 * 1024 * 1024 + 512)
        await handle.write_bytes("/root/workspace/large.bin", large)
        self.assertEqual(await handle.read_bytes("/root/workspace/large.bin"), large)

        # 分片中途失败应触发主动 DELETE 清理临时上传会话
        self.state.abort_chunk_on_offset = 1024 * 1024
        with self.assertRaises(FreestyleAPIError):
            await handle.write_bytes("/root/workspace/fail.bin", large)
        self.state.abort_chunk_on_offset = None
        self.assertTrue(self.state.deleted_uploads)

        # pause -> get_info -> list_instances -> connect -> kill
        await handle.pause()
        info_paused = await self.provider.get_info(api_key="fs_test_key", sandbox_id=handle.sandbox_id)
        self.assertEqual(info_paused.state, "paused")

        listed, complete = await self.provider.list_instances(
            api_key="fs_test_key", metadata={"purpose": "unit"}
        )
        self.assertTrue(complete)
        self.assertEqual([item.sandbox_id for item in listed], [handle.sandbox_id])

        await self.provider.connect(api_key="fs_test_key", sandbox_id=handle.sandbox_id, timeout=120)
        info_running = await self.provider.get_info(api_key="fs_test_key", sandbox_id=handle.sandbox_id)
        self.assertEqual(info_running.state, "running")

        await self.provider.kill_by_id(api_key="fs_test_key", sandbox_id=handle.sandbox_id)
        self.assertIsNone(await self.provider.get_info(api_key="fs_test_key", sandbox_id=handle.sandbox_id))

    async def test_ssrf_guard_and_error_classification(self):
        strict_provider = FreestyleProvider(base_url="http://127.0.0.1:9999")
        with self.assertRaises(ValueError):
            await strict_provider.test_connection(api_key="fs_test_key")

        # 401/402/404/409(VM_NON_RESPONSIVE)/429/500/网络/超时 分类
        self.assertEqual(
            self.provider.classify_error(FreestyleAPIError(401, "unauthorized")),
            ProviderErrorKind.AUTH,
        )
        self.assertEqual(
            self.provider.classify_error(FreestyleAPIError(402, "insufficient credit")),
            ProviderErrorKind.QUOTA_EXHAUSTED,
        )
        self.assertEqual(
            self.provider.classify_error(FreestyleAPIError(404, "not found")),
            ProviderErrorKind.NOT_FOUND,
        )
        self.assertEqual(
            self.provider.classify_error(
                FreestyleAPIError(
                    409,
                    "409 conflict",
                    json.dumps({"code": "VM_NON_RESPONSIVE", "message": "vm hung"}),
                )
            ),
            ProviderErrorKind.NETWORK,
        )
        self.assertEqual(
            self.provider.classify_error(FreestyleAPIError(429, "too many requests")),
            ProviderErrorKind.RATE_LIMITED,
        )
        self.assertEqual(
            self.provider.classify_error(
                FreestyleAPIError(
                    429,
                    "limit",
                    json.dumps({"code": "LIMIT_EXCEEDED", "message": "saved VMs plan limit reached"}),
                )
            ),
            ProviderErrorKind.QUOTA_EXHAUSTED,
        )
        self.assertEqual(
            self.provider.classify_error(FreestyleAPIError(502, "bad gateway")),
            ProviderErrorKind.NETWORK,
        )
        net_err = FreestyleAPIError(None, "Freestyle network error: connection refused")
        net_err.__cause__ = urllib.error.URLError("connection refused")
        self.assertEqual(self.provider.classify_error(net_err), ProviderErrorKind.NETWORK)
        self.assertEqual(self.provider.classify_error(TimeoutError("timed out")), ProviderErrorKind.TIMEOUT)

    async def test_metadata_sanitization_and_proxy_routing(self):
        long_install_id = "a" * 64
        handle = await self.provider.create(
            api_key="fs_test_key",
            timeout=120,
            metadata={"installation": long_install_id, "k" * 70: "v"},
        )
        sent_meta = self.state.create_payloads[-1]["metadata"]
        self.assertEqual(sent_meta["installation"], "a" * 63)
        self.assertIn("k" * 63, sent_meta)

        listed, complete = await self.provider.list_instances(
            api_key="fs_test_key",
            metadata={"installation": long_install_id},
        )
        self.assertTrue(complete)
        self.assertEqual([item.sandbox_id for item in listed], [handle.sandbox_id])
        await self.provider.kill_by_id(api_key="fs_test_key", sandbox_id=handle.sandbox_id)

        # 验证代理路由策略：本地回环绕过代理（无 ProxyHandler），公网未指定代理时继承默认代理，显式代理优先
        with patch.object(urllib.request, "getproxies", return_value={"https": "http://127.0.0.1:7890"}):
            loopback_opener = self.provider._build_opener("", "http://127.0.0.1:8080/v5/vms")
            loopback_proxy_handlers = [
                h for h in loopback_opener.handlers if isinstance(h, urllib.request.ProxyHandler)
            ]
            self.assertEqual(loopback_proxy_handlers, [])

            public_opener = self.provider._build_opener("", "https://api.freestyle.sh/v5/vms")
            public_proxy_handlers = [
                h for h in public_opener.handlers if isinstance(h, urllib.request.ProxyHandler)
            ]
            self.assertTrue(public_proxy_handlers)
            self.assertEqual(public_proxy_handlers[0].proxies, {"https": "http://127.0.0.1:7890"})

        explicit_opener = self.provider._build_opener("http://10.0.0.1:8888", "https://api.freestyle.sh/v5/vms")
        explicit_proxy_handlers = [
            h for h in explicit_opener.handlers if isinstance(h, urllib.request.ProxyHandler)
        ]
        self.assertEqual(
            explicit_proxy_handlers[0].proxies,
            {"http": "http://10.0.0.1:8888", "https": "http://10.0.0.1:8888"},
        )


class FreestyleEndToEndPluginTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.directory = TestDirectory()
        self.server, self.base_url, self.state = _start_mock_freestyle_server()
        self.patches = [
            patch.object(main_mod, "get_astrbot_data_path", lambda: self.directory.name),
            patch.object(
                media_handler.Image,
                "fromFileSystem",
                side_effect=lambda p: f"img:{Path(p).suffix}",
                create=True,
            ),
        ]
        for item in self.patches:
            item.start()
        self.context = types.SimpleNamespace(add_llm_tools=lambda *tools: None)
        self.plugin = main_mod.Main(
            self.context,
            {
                "default_provider": "freestyle",
                "enable_user_whitelist": False,
            },
        )
        self.plugin._start_maintenance = lambda: None
        self.plugin._resource_pool.save_account(provider_id="freestyle", alias="test", api_key="fs_test_key")
        self.plugin._providers.register(
            FreestyleProvider(base_url=self.base_url, allow_private_endpoint=True),
        )

    async def asyncTearDown(self):
        await self.plugin.terminate()
        for item in reversed(self.patches):
            item.stop()
        self.server.shutdown()
        self.server.server_close()
        self.state.close()
        self.directory.cleanup()

    async def test_run_python_code_full_flow_with_upload_image_pause_reconnect_and_kill(self):
        # 1) 用户先发送本地附件，确认路径提示使用运行时变量
        sample = Path(self.directory.name) / "data.txt"
        sample.write_text("41", encoding="utf-8")

        msg_file = Event("fs_user")
        msg_file.message_obj.message_id = "msg-fs-1"
        comp = media_handler.Comp.File(name="data.txt", file_id="fid-fs-1")

        async def fake_get_file():
            return str(sample)

        comp.get_file = fake_get_file
        msg_file.message_obj.message = [comp]
        await self.plugin.remember_session_files(msg_file)

        req_hint = types.SimpleNamespace(
            func_tool=types.SimpleNamespace(
                tools=[types.SimpleNamespace(name="cloud_sandbox_run_python_code", active=True)],
                get_tool=lambda n: types.SimpleNamespace(name=n, active=True)
                if n == "cloud_sandbox_run_python_code"
                else None,
            ),
            system_prompt="",
        )
        await self.plugin.inject_file_hint(msg_file, req_hint)
        self.assertIn("os.path.join(SANDBOX_UPLOAD_DIR, 'data.txt')", req_hint.system_prompt)

        # 2) 第 1 轮 run_python_code：读取上传文件、写持久变量与输出文件、通过 display() 回传 PNG、自动暂停
        ev_round1 = Event("fs_user")
        ev_round1.message_obj.message_id = "msg-fs-2"
        out1 = await self.plugin.run_python_code(
            ev_round1,
            (
                "import os\nwith open(os.path.join(SANDBOX_UPLOAD_DIR, 'data.txt'), 'r', encoding='utf-8') as f:\n"
                "    base_val = int(f.read().strip())\n"
                "with open('/root/workspace/report.txt', 'w', encoding='utf-8') as f:\n"
                "    f.write('done')\n"
                f"display({{'image/png': {_TINY_PNG_B64!r}}}, raw=True)\n"
                "print('loaded', base_val)\n"
            ),
        )
        self.assertIn("STDOUT:\nloaded 41", out1)
        self.assertIn("Image generated successfully and sent to user interface.", out1)
        self.assertIn("Sandbox auto-paused.", out1)
        self.assertEqual(len(ev_round1.sent), 1)

        session_id = self.plugin._get_session_id(ev_round1)
        meta = self.plugin.sandbox_sessions[session_id]
        vm_id = meta["sandbox_id"]
        self.assertEqual(meta["provider_id"], "freestyle")
        self.assertEqual(meta["work_dir"], "/root/workspace")
        self.assertEqual(meta["upload_dir"], "/root/workspace/uploads")
        self.assertEqual(meta["pause_mode"], PauseMode.MEMORY_AND_DISK.value)
        self.assertEqual(self.state.vms[vm_id]["state"], "paused")
        self.assertIn(vm_id, self.plugin._worker_pids)

        # 3) 第 2 轮 run_python_code：重连已暂停 VM，复用持久变量计算 base_val + 1 == 42
        ev_round2 = Event("fs_user")
        ev_round2.message_obj.message_id = "msg-fs-3"
        out2 = await self.plugin.run_python_code(ev_round2, "base_val + 1")
        self.assertIn("RESULT:\n42", out2)
        self.assertIn("Connected to existing sandbox", out2)

        # 4) 销毁会话：验证调用 DELETE 且同步清理 _worker_pids 与 Worker 部署标记
        kill_msg = await self.plugin.kill_session_sandbox(ev_round2)
        self.assertIn("Sandbox killed.", kill_msg)
        self.assertNotIn(vm_id, self.state.vms)
        self.assertNotIn(vm_id, self.plugin._worker_pids)
        self.assertNotIn(vm_id, self.plugin._python_worker._deployed_sandboxes)
        self.assertNotIn(session_id, self.plugin.sandbox_sessions)


class PocFreestyleSmokeTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.server, self.base_url, self.state = _start_mock_freestyle_server()

    async def asyncTearDown(self):
        self.server.shutdown()
        self.server.server_close()
        self.state.close()

    async def test_poc_freestyle_script_end_to_end_with_mock_server(self):
        poc_path = Path(__file__).resolve().parent.parent / "tools" / "poc_freestyle.py"
        spec = importlib.util.spec_from_file_location("poc_freestyle_test_mod", poc_path)
        poc_mod = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(poc_mod)

        summary = await poc_mod.run_poc(
            api_key="fs_test_key",
            base_url=self.base_url,
            allow_private_endpoint=True,
        )
        self.assertTrue(summary["connection"]["ok"])
        self.assertEqual(summary["round2"]["text"], "42")
        self.assertEqual(summary["round2"]["images"], 1)
        self.assertTrue(summary["killed"])
        self.assertEqual(self.state.vms, {})
