"""面向无原生 Jupyter 内核云沙箱的纯标准库常驻 Python 执行器（支持跨轮变量与绘图回传）。"""

import ast
import asyncio
import importlib
import io
import json
import os
import traceback
import types
import uuid
from contextlib import redirect_stderr, redirect_stdout

from .providers.base import ExecutionResult, SandboxHandle
from .utils import shlex_quote

RESULT_BEGIN_MARKER = "<<<ASTRBOT_PY_RESULT>>>"
RESULT_END_MARKER = "<<<END_ASTRBOT_PY_RESULT>>>"
WORKER_SERVER_PATH = "/tmp/.astrbot_py_worker.py"
WORKER_CLIENT_PATH = "/tmp/.astrbot_py_client.py"
WORKER_SOCKET_PATH = "/tmp/.astrbot_py_worker.sock"
WORKER_PID_PATH = "/tmp/.astrbot_py_worker.pid"


class WorkerDisplayResult:
    """兼容 MediaMixin._extract_image_data 与 ExecutorMixin._extract_text_result 的富媒体结果包装器。"""

    def __init__(self, payload: dict):
        self.png = payload.get("png")
        self.jpeg = payload.get("jpeg")
        self.svg = payload.get("svg")
        self.text = payload.get("text")


def _extract_display_payload(obj, raw: bool = False) -> dict:
    """将沙箱内 display() 传入的对象转换为标准 JSON 可序列化字典。"""
    if raw and isinstance(obj, dict):
        item = {}
        if obj.get("image/png"):
            item["png"] = str(obj["image/png"])
        if obj.get("image/jpeg"):
            item["jpeg"] = str(obj["image/jpeg"])
        if obj.get("image/svg+xml"):
            item["svg"] = str(obj["image/svg+xml"])
        if obj.get("text/plain") and not item:
            item["text"] = str(obj["text/plain"])
        return item

    item = {}
    for method_name, field in (
        ("_repr_png_", "png"),
        ("_repr_jpeg_", "jpeg"),
        ("_repr_svg_", "svg"),
    ):
        getter = getattr(obj, method_name, None)
        if callable(getter):
            try:
                val = getter()
            except Exception:
                val = None
            if val:
                if isinstance(val, (bytes, bytearray)):
                    import base64
                    val = base64.b64encode(bytes(val)).decode("ascii")
                item[field] = str(val)
                return item
    if obj is not None:
        item["text"] = str(obj)
    return item


def execute_in_namespace(code: str, namespace: dict, work_dir: str = "") -> dict:
    """在持久化字典命名空间中执行 Python 代码，捕获 stdout/stderr/表达式值/绘图与异常。"""
    importlib.invalidate_caches()
    if work_dir and os.path.isdir(work_dir) and not namespace.get("_astrbot_cwd_ready"):
        try:
            os.chdir(work_dir)
            namespace["_astrbot_cwd_ready"] = True
        except OSError:
            pass

    results = []

    def _display(obj, raw: bool = False):
        payload = _extract_display_payload(obj, raw=raw)
        if payload:
            results.append(payload)

    namespace.setdefault("__name__", "__main__")
    namespace["display"] = _display

    stdout_buf = io.StringIO()
    stderr_buf = io.StringIO()
    text_value = ""
    error_text = None

    with redirect_stdout(stdout_buf), redirect_stderr(stderr_buf):
        try:
            tree = ast.parse(code, filename="<sandbox>", mode="exec")
            if tree.body and isinstance(tree.body[-1], ast.Expr):
                prefix = ast.Module(body=tree.body[:-1], type_ignores=[])
                last_expr = ast.Expression(body=tree.body[-1].value)
                ast.fix_missing_locations(prefix)
                ast.fix_missing_locations(last_expr)
                if prefix.body:
                    exec(compile(prefix, "<sandbox>", "exec"), namespace, namespace)
                eval_val = eval(compile(last_expr, "<sandbox>", "eval"), namespace, namespace)
                if eval_val is not None:
                    text_value = repr(eval_val)
            else:
                exec(compile(tree, "<sandbox>", "exec"), namespace, namespace)
        except SystemExit as exc:
            if exc.code not in (None, 0):
                error_text = f"SystemExit: {exc.code}"
        except BaseException as exc:
            if isinstance(exc, KeyboardInterrupt):
                raise
            error_text = "".join(traceback.format_exception(type(exc), exc, exc.__traceback__)).strip()

    return {
        "stdout": stdout_buf.getvalue(),
        "stderr": stderr_buf.getvalue(),
        "text": text_value,
        "results": results,
        "error": error_text,
        "timed_out": False,
        "pid": os.getpid(),
    }


# 沙箱端常驻 Unix Socket 服务端脚本（纯标准库，兼容 Python 3.8+）
WORKER_SERVER_SCRIPT = r'''import ast
import base64
import importlib
import io
import json
import os
import signal
import socket
import struct
import sys
import traceback
from contextlib import redirect_stderr, redirect_stdout

SOCK_PATH = "/tmp/.astrbot_py_worker.sock"
PID_PATH = "/tmp/.astrbot_py_worker.pid"
NAMESPACE = {"__name__": "__main__"}


def _extract_display(obj, raw=False):
    if raw and isinstance(obj, dict):
        item = {}
        if obj.get("image/png"):
            item["png"] = str(obj["image/png"])
        if obj.get("image/jpeg"):
            item["jpeg"] = str(obj["image/jpeg"])
        if obj.get("image/svg+xml"):
            item["svg"] = str(obj["image/svg+xml"])
        if obj.get("text/plain") and not item:
            item["text"] = str(obj["text/plain"])
        return item
    item = {}
    for method_name, field in (("_repr_png_", "png"), ("_repr_jpeg_", "jpeg"), ("_repr_svg_", "svg")):
        getter = getattr(obj, method_name, None)
        if callable(getter):
            try:
                val = getter()
            except Exception:
                val = None
            if val:
                if isinstance(val, (bytes, bytearray)):
                    val = base64.b64encode(bytes(val)).decode("ascii")
                item[field] = str(val)
                return item
    if obj is not None:
        item["text"] = str(obj)
    return item


def _alarm_handler(signum, frame):
    raise TimeoutError("Execution timed out")


def _run_code(code, work_dir, timeout_sec=0):
    importlib.invalidate_caches()
    if work_dir and os.path.isdir(work_dir) and not NAMESPACE.get("_astrbot_cwd_ready"):
        try:
            os.chdir(work_dir)
            NAMESPACE["_astrbot_cwd_ready"] = True
        except OSError:
            pass

    results = []

    def _display(obj, raw=False):
        payload = _extract_display(obj, raw=raw)
        if payload:
            results.append(payload)

    NAMESPACE["display"] = _display
    out_buf = io.StringIO()
    err_buf = io.StringIO()
    text_value = ""
    error_text = None
    timed_out = False

    has_sigalrm = hasattr(signal, "SIGALRM") and hasattr(signal, "alarm") and int(timeout_sec or 0) > 0
    old_handler = None
    if has_sigalrm:
        old_handler = signal.signal(signal.SIGALRM, _alarm_handler)
        signal.alarm(int(timeout_sec))

    with redirect_stdout(out_buf), redirect_stderr(err_buf):
        try:
            tree = ast.parse(code, filename="<sandbox>", mode="exec")
            if tree.body and isinstance(tree.body[-1], ast.Expr):
                prefix = ast.Module(body=tree.body[:-1], type_ignores=[])
                last_expr = ast.Expression(body=tree.body[-1].value)
                ast.fix_missing_locations(prefix)
                ast.fix_missing_locations(last_expr)
                if prefix.body:
                    exec(compile(prefix, "<sandbox>", "exec"), NAMESPACE, NAMESPACE)
                eval_val = eval(compile(last_expr, "<sandbox>", "eval"), NAMESPACE, NAMESPACE)
                if eval_val is not None:
                    text_value = repr(eval_val)
            else:
                exec(compile(tree, "<sandbox>", "exec"), NAMESPACE, NAMESPACE)
        except TimeoutError as exc:
            timed_out = True
            error_text = str(exc) or "Execution timed out"
        except SystemExit as exc:
            if exc.code not in (None, 0):
                error_text = f"SystemExit: {exc.code}"
        except Exception as exc:
            error_text = "".join(traceback.format_exception(type(exc), exc, exc.__traceback__)).strip()
        finally:
            if has_sigalrm:
                signal.alarm(0)
                signal.signal(signal.SIGALRM, old_handler)

    return {
        "stdout": out_buf.getvalue(),
        "stderr": err_buf.getvalue(),
        "text": text_value,
        "results": results,
        "error": error_text,
        "timed_out": timed_out,
        "pid": os.getpid(),
    }


def _recv_frame(conn):
    header = b""
    while len(header) < 4:
        chunk = conn.recv(4 - len(header))
        if not chunk:
            return None
        header += chunk
    (length,) = struct.unpack("!I", header)
    data = bytearray()
    while len(data) < length:
        chunk = conn.recv(min(65536, length - len(data)))
        if not chunk:
            break
        data.extend(chunk)
    return bytes(data)


def _send_frame(conn, payload_bytes):
    conn.sendall(struct.pack("!I", len(payload_bytes)) + payload_bytes)


def main():
    if os.path.exists(SOCK_PATH):
        try:
            os.unlink(SOCK_PATH)
        except OSError:
            pass
    with open(PID_PATH, "w", encoding="utf-8") as fp:
        fp.write(str(os.getpid()))
    srv = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
    srv.bind(SOCK_PATH)
    srv.listen(4)
    while True:
        conn, _ = srv.accept()
        try:
            raw = _recv_frame(conn)
            if not raw:
                continue
            req = json.loads(raw.decode("utf-8"))
            resp = _run_code(req.get("code", ""), req.get("work_dir", ""), req.get("timeout", 0))
            _send_frame(conn, json.dumps(resp, ensure_ascii=False).encode("utf-8"))
        except Exception as exc:
            err = {
                "stdout": "",
                "stderr": "",
                "text": "",
                "results": [],
                "error": str(exc),
                "timed_out": False,
                "pid": os.getpid(),
            }
            try:
                _send_frame(conn, json.dumps(err, ensure_ascii=False).encode("utf-8"))
            except OSError:
                pass
        finally:
            conn.close()


if __name__ == "__main__":
    main()
'''


# 沙箱端单次调用客户端（通过文件读取代码，缺失常驻服务时后台拉起并标记 restarted）
WORKER_CLIENT_SCRIPT = r'''import json
import os
import signal
import socket
import struct
import subprocess
import sys
import time

try:
    import fcntl
except ImportError:
    fcntl = None

SOCK_PATH = "/tmp/.astrbot_py_worker.sock"
PID_PATH = "/tmp/.astrbot_py_worker.pid"
LOCK_PATH = "/tmp/.astrbot_py_worker.lock"
SERVER_PATH = "/tmp/.astrbot_py_worker.py"
BEGIN_MARK = "<<<ASTRBOT_PY_RESULT>>>"
END_MARK = "<<<END_ASTRBOT_PY_RESULT>>>"


def _connect():
    sock = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
    sock.connect(SOCK_PATH)
    return sock


def _kill_stuck_server():
    pid = None
    try:
        with open(PID_PATH, "r", encoding="utf-8") as fp:
            pid = int(fp.read().strip())
        if hasattr(signal, "SIGKILL"):
            os.kill(pid, signal.SIGKILL)
        else:
            os.kill(pid, signal.SIGTERM)
    except Exception:
        pid = None
    if pid is not None:
        deadline = time.monotonic() + 0.5
        while time.monotonic() < deadline:
            try:
                os.kill(pid, 0)
                time.sleep(0.02)
            except OSError:
                break
    for path in (SOCK_PATH, PID_PATH):
        try:
            if os.path.exists(path):
                os.unlink(path)
        except OSError:
            pass


def _ensure_server(timeout_sec):
    try:
        return _connect(), False
    except OSError:
        pass
    lock_fp = open(LOCK_PATH, "w", encoding="utf-8")
    try:
        if fcntl is not None:
            fcntl.flock(lock_fp.fileno(), fcntl.LOCK_EX)
        try:
            return _connect(), False
        except OSError:
            pass
        devnull = open(os.devnull, "r+b")
        try:
            subprocess.Popen(
                [sys.executable, SERVER_PATH],
                stdin=devnull,
                stdout=devnull,
                stderr=devnull,
                start_new_session=True,
                close_fds=True,
            )
        finally:
            devnull.close()
        deadline = time.monotonic() + min(5.0, max(1.0, float(timeout_sec)))
        last_err = None
        while time.monotonic() < deadline:
            try:
                return _connect(), True
            except OSError as exc:
                last_err = exc
                time.sleep(0.05)
        raise RuntimeError("Python worker failed to start: " + str(last_err))
    finally:
        if fcntl is not None:
            try:
                fcntl.flock(lock_fp.fileno(), fcntl.LOCK_UN)
            except OSError:
                pass
        lock_fp.close()


def _recv_frame(conn):
    header = b""
    while len(header) < 4:
        chunk = conn.recv(4 - len(header))
        if not chunk:
            raise EOFError("Worker closed connection unexpectedly")
        header += chunk
    (length,) = struct.unpack("!I", header)
    data = bytearray()
    while len(data) < length:
        chunk = conn.recv(min(65536, length - len(data)))
        if not chunk:
            break
        data.extend(chunk)
    return bytes(data)


def main():
    req_path = sys.argv[1]
    timeout_sec = int(float(sys.argv[2])) if len(sys.argv) > 2 else 60
    try:
        with open(req_path, "r", encoding="utf-8") as fp:
            payload = fp.read().encode("utf-8")
    finally:
        try:
            os.unlink(req_path)
        except OSError:
            pass

    conn, restarted = _ensure_server(timeout_sec)
    conn.settimeout(float(timeout_sec) + 2.0)
    try:
        conn.sendall(struct.pack("!I", len(payload)) + payload)
        raw_resp = _recv_frame(conn)
    except socket.timeout:
        _kill_stuck_server()
        resp = {
            "stdout": "",
            "stderr": "",
            "text": "",
            "results": [],
            "error": "Execution timed out",
            "timed_out": True,
            "restarted": True,
        }
        print(BEGIN_MARK + json.dumps(resp, ensure_ascii=False) + END_MARK)
        return
    finally:
        conn.close()

    resp = json.loads(raw_resp.decode("utf-8"))
    resp["restarted"] = restarted
    print(BEGIN_MARK + json.dumps(resp, ensure_ascii=False) + END_MARK)


if __name__ == "__main__":
    main()
'''


def _parse_worker_envelope(stdout: str) -> dict:
    """从沙箱命令行输出中提取哨兵包裹的 Worker JSON 信封。"""
    start = stdout.find(RESULT_BEGIN_MARKER)
    end = stdout.find(RESULT_END_MARKER, start + len(RESULT_BEGIN_MARKER)) if start != -1 else -1
    if start == -1 or end == -1:
        raise RuntimeError(f"Managed Python worker returned invalid output: {stdout[:200]}")
    raw_json = stdout[start + len(RESULT_BEGIN_MARKER):end]
    return json.loads(raw_json)


class ManagedPythonWorker:
    """管理沙箱内常驻 Python Worker 的脚本部署、并发隔离、代码投递与进程重启感知。"""

    def __init__(self):
        self._deployed_sandboxes: set[str] = set()
        self._locks: dict[str, asyncio.Lock] = {}

    def _get_lock(self, sandbox_id: str) -> asyncio.Lock | None:
        if not sandbox_id:
            return None
        lock = self._locks.get(sandbox_id)
        if lock is None:
            lock = asyncio.Lock()
            self._locks[sandbox_id] = lock
        return lock

    def invalidate(self, sandbox_id: str) -> None:
        """沙箱销毁后移除已部署标记并释放空闲会话锁。"""
        if sandbox_id:
            self._deployed_sandboxes.discard(sandbox_id)
            lock = self._locks.get(sandbox_id)
            if lock is not None and not lock.locked():
                self._locks.pop(sandbox_id, None)

    async def _deploy_scripts(self, handle: SandboxHandle) -> None:
        await handle.write_bytes(WORKER_SERVER_PATH, WORKER_SERVER_SCRIPT.encode("utf-8"))
        await handle.write_bytes(WORKER_CLIENT_PATH, WORKER_CLIENT_SCRIPT.encode("utf-8"))
        if handle.sandbox_id:
            self._deployed_sandboxes.add(handle.sandbox_id)

    async def execute(
        self,
        handle: SandboxHandle,
        code: str,
        *,
        timeout: int,
        on_stdout=None,
        on_stderr=None,
        on_result=None,
        known_pid: int | None = None,
    ) -> tuple[ExecutionResult, int | None]:
        """在目标沙箱运行一段 Python 代码并返回标准化 ExecutionResult 与当前 Worker PID。"""
        lock = self._get_lock(handle.sandbox_id)
        if lock is None:
            return await self._execute_locked(
                handle,
                code,
                timeout=timeout,
                on_stdout=on_stdout,
                on_stderr=on_stderr,
                on_result=on_result,
                known_pid=known_pid,
            )
        async with lock:
            return await self._execute_locked(
                handle,
                code,
                timeout=timeout,
                on_stdout=on_stdout,
                on_stderr=on_stderr,
                on_result=on_result,
                known_pid=known_pid,
            )

    async def _execute_locked(
        self,
        handle: SandboxHandle,
        code: str,
        *,
        timeout: int,
        on_stdout=None,
        on_stderr=None,
        on_result=None,
        known_pid: int | None = None,
    ) -> tuple[ExecutionResult, int | None]:
        if not handle.sandbox_id or handle.sandbox_id not in self._deployed_sandboxes:
            await self._deploy_scripts(handle)

        req_path = f"/tmp/.astrbot_req_{uuid.uuid4().hex}.json"
        req_bytes = json.dumps(
            {"code": code, "work_dir": handle.work_dir, "timeout": int(timeout)},
            ensure_ascii=False,
        ).encode("utf-8")
        await handle.write_bytes(req_path, req_bytes)

        cmd = (
            f"python3 {shlex_quote(WORKER_CLIENT_PATH)} "
            f"{shlex_quote(req_path)} {int(timeout)}"
        )
        cmd_res = await handle.run_command(cmd, timeout=int(timeout) + 5)
        if getattr(cmd_res, "timed_out", False):
            raise TimeoutError(f"Execution timed out (>{timeout}s).")
        exit_code = getattr(cmd_res, "exit_code", 0)
        raw_stdout = str(getattr(cmd_res, "stdout", "") or "")
        raw_stderr = str(getattr(cmd_res, "stderr", "") or "")

        if RESULT_BEGIN_MARKER not in raw_stdout and exit_code not in (0, None):
            # 若沙箱磁盘被重建导致客户端脚本丢失，尝试重部署一次并重试
            if "No such file" in raw_stderr or "can't open file" in raw_stderr:
                await self._deploy_scripts(handle)
                await handle.write_bytes(req_path, req_bytes)
                cmd_res = await handle.run_command(cmd, timeout=int(timeout) + 5)
                if getattr(cmd_res, "timed_out", False):
                    raise TimeoutError(f"Execution timed out (>{timeout}s).")
                raw_stdout = str(getattr(cmd_res, "stdout", "") or "")
                raw_stderr = str(getattr(cmd_res, "stderr", "") or "")
                exit_code = getattr(cmd_res, "exit_code", 0)

        if RESULT_BEGIN_MARKER not in raw_stdout:
            detail = (raw_stderr or raw_stdout or f"exit_code={exit_code}").strip()
            raise RuntimeError(f"Managed Python worker failed: {detail[:400]}")

        envelope = _parse_worker_envelope(raw_stdout)
        if envelope.get("timed_out"):
            raise TimeoutError(f"Execution timed out (>{timeout}s).")
        stdout = str(envelope.get("stdout") or "")
        stderr = str(envelope.get("stderr") or "")
        text = str(envelope.get("text") or "")
        error = envelope.get("error")
        pid = envelope.get("pid")
        restarted = bool(envelope.get("restarted"))

        if stdout and callable(on_stdout):
            on_stdout(types.SimpleNamespace(line=stdout))
        if stderr and callable(on_stderr):
            on_stderr(types.SimpleNamespace(line=stderr))

        wrapped_results = []
        for item in envelope.get("results") or ():
            if isinstance(item, dict):
                wrapped = WorkerDisplayResult(item)
                wrapped_results.append(wrapped)
                if callable(on_result):
                    on_result(wrapped)

        variables_reset = bool(
            known_pid is not None
            and (restarted or (pid is not None and pid != known_pid))
        )
        return (
            ExecutionResult(
                stdout=stdout,
                stderr=stderr,
                text=text,
                results=wrapped_results,
                error=error,
                raw=envelope,
                variables_reset=variables_reset,
            ),
            pid,
        )
