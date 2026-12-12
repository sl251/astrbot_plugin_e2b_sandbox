"""Freestyle MicroVM 最小真实 PoC 验证脚本（纯 REST + 托管 Python Worker 全链路验证）。"""

import argparse
import asyncio
import importlib.util
import os
import posixpath
import sys
import types
from pathlib import Path

_REPO_ROOT = Path(__file__).resolve().parent.parent


def _load_poc_components():
    """以独立合成包加载插件核心模块，兼容任意仓库目录名与直接脚本运行。"""
    pkg_name = "astrbot_freestyle_poc"
    if pkg_name not in sys.modules:
        pkg = types.ModuleType(pkg_name)
        pkg.__path__ = [str(_REPO_ROOT)]
        sys.modules[pkg_name] = pkg

    def _load(submod: str):
        full = f"{pkg_name}.{submod}"
        if full in sys.modules:
            return sys.modules[full]
        parts = submod.split(".")
        if len(parts) > 1:
            subpkg_name = f"{pkg_name}.{parts[0]}"
            if subpkg_name not in sys.modules:
                subpkg = types.ModuleType(subpkg_name)
                subpkg.__path__ = [str(_REPO_ROOT / parts[0])]
                sys.modules[subpkg_name] = subpkg
        file_path = _REPO_ROOT.joinpath(*parts)
        target = file_path.with_suffix(".py") if file_path.with_suffix(".py").is_file() else file_path / "__init__.py"
        spec = importlib.util.spec_from_file_location(full, target)
        mod = importlib.util.module_from_spec(spec)
        sys.modules[full] = mod
        spec.loader.exec_module(mod)
        return mod

    providers_mod = _load("providers")
    worker_mod = _load("python_worker")
    return providers_mod.FreestyleProvider, worker_mod.ManagedPythonWorker


FreestyleProvider, ManagedPythonWorker = _load_poc_components()


async def run_poc(
    *,
    api_key: str,
    base_url: str = "",
    proxy: str = "",
    template: str = "",
    allow_private_endpoint: bool = False,
    keep_vm: bool = False,
) -> dict:
    """执行 Freestyle 连通性、建机、跨轮状态、文件与图片回传、暂停恢复及清理闭环。"""
    provider = (
        FreestyleProvider(base_url=base_url, allow_private_endpoint=allow_private_endpoint)
        if base_url
        else FreestyleProvider(allow_private_endpoint=allow_private_endpoint)
    )
    worker = ManagedPythonWorker()
    vm_id = ""
    summary = {
        "vm_id": "",
        "connection": {},
        "round1": {},
        "round2": {},
        "round3": {},
        "killed": False,
    }

    print("[1/7] 正在测试 Freestyle API 连通性...")
    conn_info = await provider.test_connection(api_key=api_key, proxy=proxy)
    summary["connection"] = conn_info
    print(f"      连通性正常，延迟: {conn_info.get('latency_ms')} ms")

    try:
        print("[2/7] 正在创建 Freestyle MicroVM 实例...")
        handle = await provider.create(
            api_key=api_key,
            timeout=300,
            proxy=proxy,
            template=template,
            metadata={"purpose": "astrbot_phase1_poc"},
        )
        vm_id = handle.sandbox_id
        summary["vm_id"] = vm_id
        print(f"      创建成功，VM ID: {vm_id}，工作目录: {handle.work_dir}")

        known_pid = None
        sample_file = posixpath.join(handle.work_dir, "poc_note.txt")

        print("[3/7] 第 1 轮执行：写入跨轮变量 x = 21 与工作区文件...")
        code_round1 = (
            "x = 21\n"
            f"with open({sample_file!r}, 'w', encoding='utf-8') as f:\n"
            "    f.write('hello freestyle poc')\n"
            "print('round1_done')\n"
        )
        res1, known_pid = await worker.execute(handle, code_round1, timeout=30, known_pid=known_pid)
        if res1.error:
            raise RuntimeError(f"第 1 轮执行失败: {res1.error}")
        print(f"      第 1 轮输出: {res1.stdout.strip()} (Worker PID={known_pid})")

        print("[4/7] 第 2 轮执行：验证跨轮变量 (x * 2 == 42)、display() 富媒体回传及文件读取...")
        # 最小 1x1 透明 PNG Base64，验证与原生 E2B 兼容的 display() 绘图回传链路
        tiny_png_b64 = (
            "iVBORw0KGgoAAAANSUhEUgAAAAEAAAABCAQAAAC1HAwCAAAAC0lEQVR42mNk"
            "+A8AAQUBAScY42YAAAAASUVORK5CYII="
        )
        code_round2 = (
            f"with open({sample_file!r}, 'r', encoding='utf-8') as f:\n"
            "    note = f.read()\n"
            "print('file_note=' + note)\n"
            f"display({{'image/png': {tiny_png_b64!r}}}, raw=True)\n"
            "x * 2\n"
        )
        res2, known_pid = await worker.execute(handle, code_round2, timeout=30, known_pid=known_pid)
        if res2.error:
            raise RuntimeError(f"第 2 轮执行失败: {res2.error}")
        if res2.text.strip() != "42":
            raise RuntimeError(f"跨轮求值结果异常，期望 '42'，实际: {res2.text!r}")
        if not res2.results or not getattr(res2.results[0], "png", None):
            raise RuntimeError("未捕获到 display() 回传的 PNG 图片数据。")
        print(
            f"      第 2 轮验证通过：表达式结果={res2.text}，文件={res2.stdout.strip()}，"
            f"捕获图像={len(res2.results)} 张，variables_reset={res2.variables_reset}"
        )

        print("[5/7] 正在暂停 VM（pause）...")
        await handle.pause()
        print("      VM 已暂停。")

        print("[6/7] 正在唤醒重连 VM（connect）...")
        reconnected = await provider.connect(
            api_key=api_key,
            sandbox_id=vm_id,
            timeout=300,
            proxy=proxy,
        )
        print("      VM 重连成功。")

        print("[7/7] 第 3 轮执行：验证唤醒后工作区文件与内存态...")
        code_round3 = (
            f"with open({sample_file!r}, 'r', encoding='utf-8') as f:\n"
            "    restored_note = f.read()\n"
            "has_x = 'x' in globals()\n"
            "print(f'file={restored_note}; has_x={has_x}')\n"
            "x * 2 if has_x else restored_note\n"
        )
        res3, known_pid = await worker.execute(reconnected, code_round3, timeout=30, known_pid=known_pid)
        if res3.error:
            raise RuntimeError(f"第 3 轮执行失败: {res3.error}")
        print(
            f"      第 3 轮输出: {res3.stdout.strip()}，表达式={res3.text}，"
            f"variables_reset={res3.variables_reset} (Worker PID={known_pid})"
        )

        summary["round1"] = {"stdout": res1.stdout, "pid": known_pid}
        summary["round2"] = {"stdout": res2.stdout, "text": res2.text, "images": len(res2.results)}
        summary["round3"] = {
            "stdout": res3.stdout,
            "text": res3.text,
            "variables_reset": res3.variables_reset,
        }
        return summary
    finally:
        if vm_id and not keep_vm:
            print(f"[清理] 正在销毁测试 VM: {vm_id}...")
            try:
                await provider.kill_by_id(api_key=api_key, sandbox_id=vm_id, proxy=proxy)
                summary["killed"] = True
                print("      VM 已销毁。")
            except Exception as exc:
                print(f"      警告：清理 VM {vm_id} 失败: {exc}", file=sys.stderr)
        elif vm_id and keep_vm:
            print(f"[保留] 已按 --keep 参数保留 VM: {vm_id}")


def _build_arg_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        description="Freestyle 云沙箱与托管 Python Worker 最小全链路 PoC 验证工具",
    )
    parser.add_argument(
        "--api-key",
        default="",
        help="Freestyle API Key（默认读取环境变量 FREESTYLE_API_KEY）",
    )
    parser.add_argument(
        "--base-url",
        default="",
        help="自定义 API 基地址（默认读取环境变量 FREESTYLE_BASE_URL，留空使用官方地址）",
    )
    parser.add_argument(
        "--proxy",
        default="",
        help="HTTP/HTTPS 代理地址（默认读取环境变量 HTTPS_PROXY / HTTP_PROXY）",
    )
    parser.add_argument(
        "--snapshot",
        default="",
        help="可选基础快照或自定义快照标识（例如 freestyle/ubuntu-sm，留空则使用平台默认镜像）",
    )
    parser.add_argument(
        "--allow-private-endpoint",
        action="store_true",
        help="允许连接本地或私网端点（仅限本地联调测试环境使用）",
    )
    parser.add_argument(
        "--keep",
        action="store_true",
        help="测试结束后保留 VM 不自动销毁（默认在 finally 中强制销毁以防残留）",
    )
    return parser


def main(argv=None) -> int:
    parser = _build_arg_parser()
    args = parser.parse_args(argv)
    api_key = (args.api_key or os.environ.get("FREESTYLE_API_KEY", "")).strip()
    if not api_key:
        print("错误：缺少 Freestyle API Key，请传入 --api-key 或设置环境变量 FREESTYLE_API_KEY。", file=sys.stderr)
        return 2
    base_url = (args.base_url or os.environ.get("FREESTYLE_BASE_URL", "")).strip()
    proxy = (
        args.proxy
        or os.environ.get("HTTPS_PROXY")
        or os.environ.get("HTTP_PROXY")
        or ""
    ).strip()
    asyncio.run(
        run_poc(
            api_key=api_key,
            base_url=base_url,
            proxy=proxy,
            template=str(args.snapshot or "").strip(),
            allow_private_endpoint=args.allow_private_endpoint,
            keep_vm=args.keep,
        )
    )
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
