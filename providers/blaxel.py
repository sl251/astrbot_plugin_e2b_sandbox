"""Blaxel MicroVM 云沙箱纯 REST Provider 适配器（零第三方重依赖，支持自动缩容休眠）。"""

import asyncio
import json
import re
import time
import types
import urllib.error
import urllib.parse
import urllib.request
import uuid

from ..file_transfer import HTTPOnlyRedirectHandler, SafeHTTPHandler, SafeHTTPSHandler, validate_http_url
from .base import (
    CapabilityFlags,
    CloudSandboxInfo,
    PauseMode,
    ProviderErrorKind,
    SandboxHandle,
    SandboxProvider,
)

DEFAULT_BLAXEL_CONTROL_URL = "https://api.blaxel.ai/v0"
DEFAULT_BLAXEL_RUNTIME_URL = "https://run.blaxel.ai"
DEFAULT_BLAXEL_IMAGE = "blaxel/base-image:latest"
DEFAULT_BLAXEL_WORK_DIR = "/blaxel"
DEFAULT_BLAXEL_UPLOAD_DIR = "/blaxel/uploads"
_SANDBOX_NAME_CLEAN_RE = re.compile(r"[^a-z0-9-]+")


class BlaxelAPIError(RuntimeError):
    """Blaxel REST API 结构化异常，携带 HTTP 状态码与服务端正文。"""

    def __init__(self, status_code: int | None, message: str, body: str = ""):
        super().__init__(message)
        self.status_code = status_code
        self.body = body


def _parse_json_bytes(raw: bytes):
    if not raw:
        return {}
    return json.loads(raw.decode("utf-8"))


def _split_key_and_workspace(api_key: str, options: dict | None = None) -> tuple[str, str]:
    """支持从 options.workspace 或 `workspace:api_key` 复合凭据解析工作区。"""
    opts = options or {}
    workspace = str(opts.get("workspace") or "").strip()
    token = str(api_key or "").strip()
    if not workspace and ":" in token and not token.startswith(("http://", "https://")):
        prefix, rest = token.split(":", 1)
        if prefix.strip() and rest.strip() and " " not in prefix:
            workspace, token = prefix.strip(), rest.strip()
    return token, workspace


def _encode_multipart_file(remote_path: str, content: bytes) -> tuple[bytes, str]:
    """按 Blaxel sandbox-api PUT /filesystem/{path} 规范构造标准 multipart/form-data 请求体。"""
    boundary = f"----astrbot-blaxel-{uuid.uuid4().hex}"
    parts = [
        f"--{boundary}\r\n"
        f'Content-Disposition: form-data; name="permissions"\r\n\r\n'
        f"0644\r\n".encode("utf-8"),
        f"--{boundary}\r\n"
        f'Content-Disposition: form-data; name="path"\r\n\r\n'
        f"{remote_path}\r\n".encode("utf-8"),
        f"--{boundary}\r\n"
        f'Content-Disposition: form-data; name="file"; filename="binary-file.bin"\r\n'
        f"Content-Type: application/octet-stream\r\n\r\n".encode("utf-8")
        + content
        + b"\r\n",
        f"--{boundary}--\r\n".encode("utf-8"),
    ]
    return b"".join(parts), f"multipart/form-data; boundary={boundary}"


class BlaxelSandboxHandle(SandboxHandle):
    """Blaxel MicroVM 运行时操作句柄。"""

    def __init__(
        self,
        provider: "BlaxelProvider",
        sandbox_id: str,
        *,
        api_key: str,
        workspace: str,
        runtime_url: str,
        proxy: str = "",
        options: dict | None = None,
    ):
        self._provider = provider
        self.sandbox_id = str(sandbox_id)
        self._api_key = api_key
        self._workspace = workspace
        self._runtime_url = runtime_url.rstrip("/")
        self._proxy = proxy
        self._options = options
        self.provider_id = provider.provider_id
        self.work_dir = provider.work_dir
        self.upload_dir = provider.upload_dir
        self.capabilities = provider.capabilities

    async def run_command(self, command: str, timeout: int = 60):
        # Blaxel ProcessRequest.timeout 单位为秒
        sec = max(1, min(600, int(timeout)))
        payload = {
            "command": command,
            "workingDir": self.work_dir,
            "waitForCompletion": True,
            "timeout": sec,
        }
        data = await self._provider._request_json(
            "POST",
            "/process",
            base_url=self._runtime_url,
            api_key=self._api_key,
            workspace=self._workspace,
            proxy=self._proxy,
            body=payload,
            timeout=max(30, sec + 30),
        )
        stdout = data.get("stdout") or ""
        stderr = data.get("stderr") or ""
        if not stdout and not stderr and data.get("logs"):
            stdout = str(data["logs"])
        exit_code = data.get("exitCode")
        status = str(data.get("status") or "").lower()
        timed_out = exit_code is None and status in ("timeout", "timed_out", "killed")
        return types.SimpleNamespace(
            stdout=stdout,
            stderr=stderr,
            exit_code=-1 if exit_code is None else int(exit_code),
            timed_out=timed_out,
        )

    async def read_bytes(self, remote_path: str, timeout: int = 30) -> bytes:
        clean_path = urllib.parse.quote(remote_path.lstrip("/"), safe="/")
        return await self._provider._request_bytes(
            "GET",
            f"/filesystem/{clean_path}",
            base_url=self._runtime_url,
            api_key=self._api_key,
            workspace=self._workspace,
            proxy=self._proxy,
            extra_headers={"Accept": "application/octet-stream"},
            timeout=max(15, int(timeout)),
        )

    async def write_bytes(self, remote_path: str, content: bytes) -> None:
        clean_path = urllib.parse.quote(remote_path.lstrip("/"), safe="/")
        raw_body, content_type = _encode_multipart_file(remote_path, content)
        await self._provider._request_bytes(
            "PUT",
            f"/filesystem/{clean_path}",
            base_url=self._runtime_url,
            api_key=self._api_key,
            workspace=self._workspace,
            proxy=self._proxy,
            raw_body=raw_body,
            content_type=content_type,
            timeout=60,
        )

    async def pause(self):
        return await self._provider.pause_by_id(
            api_key=self._api_key,
            sandbox_id=self.sandbox_id,
            proxy=self._proxy,
            options={**(self._options or {}), "workspace": self._workspace},
        )


class BlaxelProvider(SandboxProvider):
    """基于 Blaxel 控制面与 Sandbox 运行面 REST API 的适配器。"""

    provider_id = "blaxel"
    display_name = "Blaxel"
    api_version = "1"
    work_dir = DEFAULT_BLAXEL_WORK_DIR
    upload_dir = DEFAULT_BLAXEL_UPLOAD_DIR
    automatic_standby = True
    min_create_interval_seconds = 0.0
    free_tier_summary = "$200 免费赠金免绑卡 · 自动缩容零费用待机（25ms 恢复）"
    default_lane = "one_time_credit"
    config_schema = (
        {"name": "workspace", "label": "Workspace 名称", "type": "string", "placeholder": "也可在 Key 中写为 workspace:bl_xxx"},
        {"name": "region", "label": "区域 (Region)", "type": "string", "placeholder": "如 us-pdx-1（留空自动分配）"},
        {"name": "template", "label": "基础镜像", "type": "string", "placeholder": DEFAULT_BLAXEL_IMAGE},
        {"name": "memory_mb", "label": "内存上限 (MB)", "type": "int", "default": 4096},
        {"name": "base_url", "label": "控制面 API 地址", "type": "string", "placeholder": DEFAULT_BLAXEL_CONTROL_URL},
        {"name": "runtime_url", "label": "运行面代理基地址", "type": "string", "placeholder": DEFAULT_BLAXEL_RUNTIME_URL},
        {"name": "allow_private_endpoint", "label": "允许私网端点", "type": "bool", "default": False},
    )

    def __init__(
        self,
        control_url: str = DEFAULT_BLAXEL_CONTROL_URL,
        runtime_url: str = DEFAULT_BLAXEL_RUNTIME_URL,
        *,
        allow_private_endpoint: bool = False,
    ):
        self._default_control_url = control_url.rstrip("/")
        self._default_runtime_url = runtime_url.rstrip("/")
        self._allow_private_endpoint = bool(allow_private_endpoint)

    @property
    def capabilities(self) -> CapabilityFlags:
        return CapabilityFlags(
            native_code_interpreter=False,
            pause_mode=PauseMode.MEMORY_AND_DISK,
            reconnect=True,
            extend_timeout=False,
            inventory_list=True,
            metadata_filter=True,
            quota_query=False,
            custom_template=True,
        )

    def _resolve_control_url(self, options: dict | None = None) -> str:
        raw = str((options or {}).get("base_url") or self._default_control_url).strip().rstrip("/")
        allow_private = self._allow_private_endpoint or bool((options or {}).get("allow_private_endpoint"))
        if raw != DEFAULT_BLAXEL_CONTROL_URL and not allow_private:
            validate_http_url(raw)
        return raw

    def _resolve_runtime_url(
        self,
        sandbox_id: str,
        workspace: str,
        *,
        metadata_url: str = "",
        options: dict | None = None,
    ) -> str:
        allow_private = self._allow_private_endpoint or bool((options or {}).get("allow_private_endpoint"))
        if metadata_url:
            clean = metadata_url.strip().rstrip("/")
            if not allow_private:
                validate_http_url(clean)
            return clean
        base = str((options or {}).get("runtime_url") or self._default_runtime_url).strip().rstrip("/")
        if base != DEFAULT_BLAXEL_RUNTIME_URL and not allow_private:
            validate_http_url(base)
        ws_seg = urllib.parse.quote(workspace, safe="") if workspace else "default"
        return f"{base}/{ws_seg}/sandboxes/{urllib.parse.quote(sandbox_id, safe='')}"

    def api_error_status(self, exc: BaseException) -> int | None:
        return getattr(exc, "status_code", None)

    @staticmethod
    def _extract_error_code(exc: BaseException) -> str:
        raw = getattr(exc, "body", "")
        if not raw:
            return ""
        try:
            parsed = json.loads(raw)
            if isinstance(parsed, dict) and parsed.get("code"):
                return str(parsed["code"]).strip().upper()
        except Exception:
            pass
        return ""

    def classify_error(self, exc: BaseException) -> ProviderErrorKind:
        if isinstance(exc, (asyncio.TimeoutError, TimeoutError)):
            return ProviderErrorKind.TIMEOUT
        status = self.api_error_status(exc)
        code = self._extract_error_code(exc)
        text = (str(exc) + " " + str(getattr(exc, "body", ""))).lower()
        if status is None and any(k in text for k in ("timed out", "timeout")):
            return ProviderErrorKind.TIMEOUT
        if status in (401, 403) or code in ("UNAUTHORIZED", "FORBIDDEN"):
            return ProviderErrorKind.AUTH
        if status == 402 or (
            status in (400, 429) and any(k in text for k in ("credit", "billing", "quota", "limit", "budget"))
        ):
            return ProviderErrorKind.QUOTA_EXHAUSTED
        if status == 429:
            return ProviderErrorKind.RATE_LIMITED
        if status == 404 or code in ("NOT_FOUND", "SANDBOX_NOT_FOUND"):
            return ProviderErrorKind.NOT_FOUND
        if status in (400, 409, 422):
            return ProviderErrorKind.BAD_REQUEST
        if status is not None and status >= 500:
            return ProviderErrorKind.NETWORK
        if isinstance(exc, (urllib.error.URLError, OSError)):
            return ProviderErrorKind.NETWORK
        if isinstance(exc, BlaxelAPIError) and status is None:
            if isinstance(exc.__cause__, (urllib.error.URLError, OSError)) or "network error" in text:
                return ProviderErrorKind.NETWORK
        return ProviderErrorKind.UNKNOWN

    def _is_private_allowed(self, options: dict | None = None) -> bool:
        return self._allow_private_endpoint or (
            isinstance(options, dict) and options.get("allow_private_endpoint") is True
        )

    def _build_opener(self, proxy: str, url: str = "", allow_private: bool | None = None):
        if allow_private is None:
            allow_private = self._allow_private_endpoint
        clean_proxy = str(proxy or "").strip()
        if not allow_private:
            validate_http_url(url)
            if clean_proxy:
                return urllib.request.build_opener(
                    urllib.request.ProxyHandler({"http": clean_proxy, "https": clean_proxy}),
                    HTTPOnlyRedirectHandler(verify_dns=False),
                )
            return urllib.request.build_opener(
                SafeHTTPHandler(),
                SafeHTTPSHandler(),
                HTTPOnlyRedirectHandler(verify_dns=True),
            )
        if clean_proxy:
            return urllib.request.build_opener(
                urllib.request.ProxyHandler({"http": clean_proxy, "https": clean_proxy})
            )
        host = (urllib.parse.urlparse(url).hostname or "").lower()
        if host in ("127.0.0.1", "localhost", "::1"):
            return urllib.request.build_opener(urllib.request.ProxyHandler({}))
        return urllib.request.build_opener()

    def _sync_http(
        self,
        method: str,
        path: str,
        *,
        base_url: str,
        api_key: str,
        workspace: str,
        query: dict | None = None,
        body: dict | None = None,
        raw_body: bytes | None = None,
        content_type: str = "application/json",
        extra_headers: dict | None = None,
        proxy: str = "",
        timeout: int = 30,
    ) -> bytes:
        url = f"{base_url.rstrip('/')}{path}"
        if query:
            url += "?" + urllib.parse.urlencode({k: v for k, v in query.items() if v is not None})
        headers = {
            "Authorization": f"Bearer {api_key}",
            "Accept": "application/json, application/octet-stream",
        }
        if workspace:
            headers["X-Blaxel-Workspace"] = workspace
        data_bytes = raw_body
        if body is not None:
            data_bytes = json.dumps(body, ensure_ascii=False).encode("utf-8")
            headers["Content-Type"] = "application/json"
        elif raw_body is not None:
            headers["Content-Type"] = content_type
        if extra_headers:
            headers.update(extra_headers)

        req = urllib.request.Request(url, data=data_bytes, headers=headers, method=method)
        opener = self._build_opener(proxy, url, allow_private=self._allow_private_endpoint)
        deadline = time.monotonic() + max(5.0, float(timeout))
        try:
            with opener.open(req, timeout=timeout) as resp:
                buf = bytearray()
                while True:
                    if time.monotonic() >= deadline:
                        raise TimeoutError(f"Blaxel response timed out after {timeout}s")
                    chunk = resp.read(262144)
                    if not chunk:
                        break
                    buf.extend(chunk)
                    if time.monotonic() >= deadline:
                        raise TimeoutError(f"Blaxel response timed out after {timeout}s")
                return bytes(buf)
        except urllib.error.HTTPError as exc:
            err_body = ""
            try:
                err_body = exc.read().decode("utf-8", errors="replace")
            except Exception:
                pass
            raise BlaxelAPIError(
                exc.code,
                f"{exc.code}: Blaxel API error on {method} {path}: {err_body[:240] or exc.reason}",
                err_body,
            ) from None
        except urllib.error.URLError as exc:
            reason = getattr(exc, "reason", None)
            if isinstance(reason, TimeoutError) or "timed out" in str(reason or "").lower():
                raise TimeoutError(f"Blaxel request timed out: {reason}") from exc
            raise BlaxelAPIError(None, f"Blaxel network error: {exc.reason}") from exc

    async def _request_bytes(self, method: str, path: str, **kwargs) -> bytes:
        return await asyncio.to_thread(self._sync_http, method, path, **kwargs)

    async def _request_json(self, method: str, path: str, **kwargs):
        raw = await self._request_bytes(method, path, **kwargs)
        return _parse_json_bytes(raw)

    @staticmethod
    def _sanitize_sandbox_name(raw_name: str = "") -> str:
        clean = _SANDBOX_NAME_CLEAN_RE.sub("-", str(raw_name or "").lower()).strip("-")
        if not clean:
            clean = f"astrbot-{uuid.uuid4().hex[:12]}"
        return clean[:49].rstrip("-")

    @staticmethod
    def _map_state(raw_status: str) -> str:
        status = str(raw_status or "").strip().upper()
        # Blaxel 控制面在运行和自动待机时均返回 DEPLOYED，不能据此推断计费状态。
        if status == "DEPLOYED":
            return "deployed"
        if status in ("DEPLOYING", "RUNNING", "ACTIVE"):
            return "running"
        if status in ("ARCHIVED", "PAUSED", "SLEEPING", "STANDBY", "STOPPED"):
            return "paused"
        return "unknown"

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
    ) -> BlaxelSandboxHandle:
        if on_start is not None:
            on_start()
        token, workspace = _split_key_and_workspace(api_key, options)
        control_url = self._resolve_control_url(options)
        opts = options or {}

        labels = self.normalize_metadata(metadata)
        req_id = labels.get("request_id", "")
        sandbox_name = self._sanitize_sandbox_name(f"astrbot-{req_id[:12]}" if req_id else "")
        memory_mb = max(512, int(opts.get("memory_mb") or 4096))
        runtime_spec: dict = {
            "image": str(template or opts.get("template") or DEFAULT_BLAXEL_IMAGE).strip(),
            "memory": memory_mb,
        }
        spec: dict = {"runtime": runtime_spec}
        if opts.get("region"):
            spec["region"] = str(opts["region"]).strip()

        payload = {
            "metadata": {"name": sandbox_name, "labels": labels},
            "spec": spec,
        }
        data = await self._request_json(
            "POST",
            "/sandboxes",
            base_url=control_url,
            api_key=token,
            workspace=workspace,
            proxy=proxy,
            body=payload,
            timeout=30,
        )
        res_meta = data.get("metadata") if isinstance(data, dict) else {}
        if not isinstance(res_meta, dict):
            res_meta = {}
        actual_id = str(res_meta.get("name") or data.get("name") or sandbox_name)
        runtime_url = self._resolve_runtime_url(
            actual_id,
            workspace,
            metadata_url=str(res_meta.get("url") or ""),
            options=options,
        )
        handle = BlaxelSandboxHandle(
            self,
            actual_id,
            api_key=token,
            workspace=workspace,
            runtime_url=runtime_url,
            proxy=proxy,
            options=options,
        )
        try:
            await handle.run_command(f"mkdir -p '{self.upload_dir}'", timeout=20)
        except Exception:
            pass
        return handle

    async def connect(
        self,
        *,
        api_key: str,
        sandbox_id: str,
        timeout: int,
        proxy: str = "",
        options: dict | None = None,
    ) -> BlaxelSandboxHandle:
        token, workspace = _split_key_and_workspace(api_key, options)
        control_url = self._resolve_control_url(options)
        encoded = urllib.parse.quote(str(sandbox_id), safe="")
        data = await self._request_json(
            "GET",
            f"/sandboxes/{encoded}",
            base_url=control_url,
            api_key=token,
            workspace=workspace,
            proxy=proxy,
            timeout=20,
        )
        res_meta = data.get("metadata") if isinstance(data, dict) else {}
        if not isinstance(res_meta, dict):
            res_meta = {}
        runtime_url = self._resolve_runtime_url(
            str(sandbox_id),
            workspace,
            metadata_url=str(res_meta.get("url") or ""),
            options=options,
        )
        return BlaxelSandboxHandle(
            self,
            str(sandbox_id),
            api_key=token,
            workspace=workspace,
            runtime_url=runtime_url,
            proxy=proxy,
            options=options,
        )

    async def pause_by_id(
        self,
        *,
        api_key: str,
        sandbox_id: str,
        proxy: str = "",
        options: dict | None = None,
    ):
        # 仅在本地操作结束后调用。核实实例仍在，待机由 Blaxel 自行管理。
        info = await self.get_info(
            api_key=api_key, sandbox_id=sandbox_id, proxy=proxy, options=options,
        )
        if info is None:
            raise BlaxelAPIError(404, f"404: Sandbox {sandbox_id} not found")
        if info.state == "deployed":
            return {"sandbox_id": sandbox_id, "state": "idle", "mode": "scale_to_zero"}
        if info.state != "paused":
            raise RuntimeError("Blaxel scale-to-zero has not been confirmed yet.")
        return {"sandbox_id": sandbox_id, "state": "paused", "mode": "scale_to_zero"}

    async def kill_by_id(
        self,
        *,
        api_key: str,
        sandbox_id: str,
        proxy: str = "",
        options: dict | None = None,
    ):
        token, workspace = _split_key_and_workspace(api_key, options)
        control_url = self._resolve_control_url(options)
        encoded = urllib.parse.quote(str(sandbox_id), safe="")
        return await self._request_bytes(
            "DELETE",
            f"/sandboxes/{encoded}",
            base_url=control_url,
            api_key=token,
            workspace=workspace,
            proxy=proxy,
            timeout=30,
        )

    async def get_info(
        self,
        *,
        api_key: str,
        sandbox_id: str,
        proxy: str = "",
        timeout: int = 20,
        options: dict | None = None,
    ) -> CloudSandboxInfo | None:
        token, workspace = _split_key_and_workspace(api_key, options)
        control_url = self._resolve_control_url(options)
        encoded = urllib.parse.quote(str(sandbox_id), safe="")
        try:
            data = await self._request_json(
                "GET",
                f"/sandboxes/{encoded}",
                base_url=control_url,
                api_key=token,
                workspace=workspace,
                proxy=proxy,
                timeout=timeout,
            )
        except Exception as exc:
            if self.is_not_found(exc):
                return None
            raise
        meta = data.get("metadata") if isinstance(data, dict) else {}
        if not isinstance(meta, dict):
            meta = {}
        labels = meta.get("labels") if isinstance(meta.get("labels"), dict) else {}
        status = str(data.get("status") or meta.get("status") or "")
        return CloudSandboxInfo(
            sandbox_id=str(meta.get("name") or sandbox_id),
            state=self._map_state(status),
            metadata=dict(labels),
            provider_id=self.provider_id,
        )

    async def list_instances(
        self,
        *,
        api_key: str,
        proxy: str = "",
        metadata: dict | None = None,
        options: dict | None = None,
    ) -> tuple[list[CloudSandboxInfo], bool]:
        token, workspace = _split_key_and_workspace(api_key, options)
        control_url = self._resolve_control_url(options)
        data = await self._request_json(
            "GET",
            "/sandboxes",
            base_url=control_url,
            api_key=token,
            workspace=workspace,
            proxy=proxy,
            timeout=20,
        )
        items = data if isinstance(data, list) else (data.get("sandboxes") or data.get("items") or [])
        if not isinstance(items, list):
            return [], True
        results: list[CloudSandboxInfo] = []
        filter_labels = self.normalize_metadata(metadata)
        for item in items:
            if not isinstance(item, dict):
                continue
            meta = item.get("metadata") if isinstance(item.get("metadata"), dict) else {}
            labels = dict(meta.get("labels") or {})
            if filter_labels and not all(labels.get(k) == v for k, v in filter_labels.items()):
                continue
            raw_status = str(item.get("status") or meta.get("status") or "")
            if raw_status.upper() in ("DELETING", "TERMINATED", "DELETED"):
                continue
            results.append(
                CloudSandboxInfo(
                    sandbox_id=str(meta.get("name") or item.get("name") or ""),
                    state=self._map_state(raw_status),
                    metadata=labels,
                    provider_id=self.provider_id,
                )
            )
        return results, True

    async def test_connection(
        self, *, api_key: str, proxy: str = "", options: dict | None = None,
    ) -> dict:
        started = time.monotonic()
        items, _ = await self.list_instances(api_key=api_key, proxy=proxy, options=options)
        latency_ms = round((time.monotonic() - started) * 1000.0, 1)
        return {
            "ok": True,
            "provider_id": self.provider_id,
            "latency_ms": latency_ms,
            "running_count": sum(1 for item in items if item.state == "running"),
            "paused_count": sum(1 for item in items if item.state == "paused"),
            "saved_count": len(items),
        }
