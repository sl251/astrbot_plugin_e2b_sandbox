"""Freestyle MicroVM 云沙箱纯 REST Provider 适配器（零第三方重依赖）。"""

import asyncio
import hashlib
import json
import time
import types
import urllib.error
import urllib.parse
import urllib.request

from ..file_transfer import validate_http_url
from ..utils import shlex_quote
from .base import (
    CapabilityFlags,
    CloudSandboxInfo,
    PauseMode,
    ProviderErrorKind,
    SandboxHandle,
    SandboxProvider,
)

DEFAULT_FREESTYLE_BASE_URL = "https://api.freestyle.sh"
DEFAULT_FREESTYLE_WORK_DIR = "/root/workspace"
DEFAULT_FREESTYLE_UPLOAD_DIR = "/root/workspace/uploads"
_RESUMABLE_UPLOAD_THRESHOLD = 4 * 1024 * 1024
_UPLOAD_CHUNK_BYTES = 1024 * 1024
_DEFAULT_FIREWALL = {
    "rules": [{"action": "allow", "source": {}, "destination": {"public": True}}]
}


class FreestyleAPIError(RuntimeError):
    """Freestyle REST API 结构化异常，携带 HTTP 状态码与服务端正文。"""

    def __init__(self, status_code: int | None, message: str, body: str = ""):
        super().__init__(message)
        self.status_code = status_code
        self.body = body


def _parse_json_bytes(raw: bytes):
    if not raw:
        return {}
    return json.loads(raw.decode("utf-8"))


class FreestyleSandboxHandle(SandboxHandle):
    """Freestyle VM 运行时操作句柄。"""

    def __init__(
        self,
        provider: "FreestyleProvider",
        sandbox_id: str,
        *,
        api_key: str,
        proxy: str = "",
        options: dict | None = None,
    ):
        self._provider = provider
        self.sandbox_id = str(sandbox_id)
        self._api_key = api_key
        self._proxy = proxy
        self._options = options
        self.provider_id = provider.provider_id
        self.work_dir = provider.work_dir
        self.upload_dir = provider.upload_dir
        self.capabilities = provider.capabilities

    async def run_command(self, command: str, timeout: int = 60):
        timeout_ms = max(1000, int(timeout) * 1000)
        payload = {"command": command, "timeoutMs": timeout_ms}
        data = await self._provider._request_json(
            "POST",
            f"/v5/vms/{urllib.parse.quote(self.sandbox_id, safe='')}/exec-await",
            api_key=self._api_key,
            proxy=self._proxy,
            body=payload,
            timeout=max(30, int(timeout) + 30),
            options=self._options,
        )
        stdout = data.get("stdout") or ""
        stderr = data.get("stderr") or ""
        exit_code = data.get("statusCode")
        return types.SimpleNamespace(
            stdout=stdout,
            stderr=stderr,
            exit_code=-1 if exit_code is None else int(exit_code),
        )

    async def read_bytes(self, remote_path: str, timeout: int = 30) -> bytes:
        vm_id = urllib.parse.quote(self.sandbox_id, safe="")
        return await self._provider._request_bytes(
            "GET",
            f"/v5/vms/{vm_id}/fs/read",
            api_key=self._api_key,
            proxy=self._proxy,
            query={"path": remote_path},
            timeout=max(15, int(timeout)),
            options=self._options,
        )

    async def write_bytes(self, remote_path: str, content: bytes) -> None:
        vm_id = urllib.parse.quote(self.sandbox_id, safe="")
        digest = hashlib.sha256(content).hexdigest()
        if len(content) <= _RESUMABLE_UPLOAD_THRESHOLD:
            await self._provider._request_bytes(
                "PUT",
                f"/v5/vms/{vm_id}/fs/write",
                api_key=self._api_key,
                proxy=self._proxy,
                query={"path": remote_path, "sha256": digest},
                raw_body=content,
                content_type="application/octet-stream",
                timeout=60,
                options=self._options,
            )
            return

        # 超过 4 MiB 时采用 Freestyle 分片断点上传并在异常时主动清理服务端临时分片
        session = await self._provider._request_json(
            "POST",
            f"/v5/vms/{vm_id}/fs/uploads",
            api_key=self._api_key,
            proxy=self._proxy,
            body={"path": remote_path, "size": len(content), "sha256": digest},
            timeout=30,
            options=self._options,
        )
        upload_id = urllib.parse.quote(str(session["uploadId"]), safe="")
        upload_path = f"/v5/vms/{vm_id}/fs/uploads/{upload_id}"
        try:
            offset = int(session.get("receivedBytes") or 0)
            while offset < len(content):
                chunk = content[offset:offset + _UPLOAD_CHUNK_BYTES]
                res = await self._provider._request_json(
                    "PUT",
                    upload_path,
                    api_key=self._api_key,
                    proxy=self._proxy,
                    raw_body=chunk,
                    content_type="application/octet-stream",
                    extra_headers={"Upload-Offset": str(offset)},
                    timeout=60,
                    options=self._options,
                )
                next_offset = int(res.get("receivedBytes") or (offset + len(chunk)))
                offset = max(next_offset, offset + len(chunk))
            await self._provider._request_json(
                "POST",
                f"{upload_path}/commit",
                api_key=self._api_key,
                proxy=self._proxy,
                body={},
                timeout=30,
                options=self._options,
            )
        except BaseException:
            try:
                await self._provider._request_bytes(
                    "DELETE",
                    upload_path,
                    api_key=self._api_key,
                    proxy=self._proxy,
                    timeout=10,
                    options=self._options,
                )
            except Exception:
                pass
            raise

    async def pause(self):
        return await self._provider.pause_by_id(
            api_key=self._api_key,
            sandbox_id=self.sandbox_id,
            proxy=self._proxy,
            options=self._options,
        )


class FreestyleProvider(SandboxProvider):
    """基于官方 REST API (`/v5/vms`) 的 Freestyle MicroVM 适配器。"""

    provider_id = "freestyle"
    display_name = "Freestyle"
    api_version = "1"
    work_dir = DEFAULT_FREESTYLE_WORK_DIR
    upload_dir = DEFAULT_FREESTYLE_UPLOAD_DIR
    min_create_interval_seconds = 0.0

    def __init__(
        self,
        base_url: str = DEFAULT_FREESTYLE_BASE_URL,
        *,
        allow_private_endpoint: bool = False,
    ):
        self._default_base_url = base_url.rstrip("/")
        self._allow_private_endpoint = bool(allow_private_endpoint)

    @property
    def capabilities(self) -> CapabilityFlags:
        return CapabilityFlags(
            native_code_interpreter=False,
            pause_mode=PauseMode.MEMORY_AND_DISK,
            reconnect=True,
            extend_timeout=False,
            inventory_list=True,
            metadata_filter=False,
            quota_query=False,
            custom_template=True,
        )

    def _resolve_base_url(self, options: dict | None = None) -> str:
        raw = str((options or {}).get("base_url") or self._default_base_url).strip().rstrip("/")
        allow_private = self._allow_private_endpoint or bool((options or {}).get("allow_private_endpoint"))
        if raw != DEFAULT_FREESTYLE_BASE_URL and not allow_private:
            validate_http_url(raw)
        return raw

    def api_error_status(self, exc: BaseException) -> int | None:
        return getattr(exc, "status_code", None)

    def classify_error(self, exc: BaseException) -> ProviderErrorKind:
        if isinstance(exc, (asyncio.TimeoutError, TimeoutError)):
            return ProviderErrorKind.TIMEOUT
        status = self.api_error_status(exc)
        text = (str(exc) + " " + str(getattr(exc, "body", ""))).lower()
        if status is None and any(k in text for k in ("timed out", "timeout")):
            return ProviderErrorKind.TIMEOUT
        if status in (401, 403):
            return ProviderErrorKind.AUTH
        if status == 402 or (
            status in (400, 429)
            and any(k in text for k in ("allowance", "credit", "billing", "insufficient", "quota"))
        ):
            return ProviderErrorKind.QUOTA_EXHAUSTED
        if status == 429:
            return ProviderErrorKind.RATE_LIMITED
        if status == 404:
            return ProviderErrorKind.NOT_FOUND
        if status in (400, 409, 422):
            return ProviderErrorKind.BAD_REQUEST
        if status is not None and status >= 500:
            return ProviderErrorKind.NETWORK
        if isinstance(exc, (urllib.error.URLError, OSError)):
            return ProviderErrorKind.NETWORK
        if isinstance(exc, FreestyleAPIError) and status is None:
            if isinstance(exc.__cause__, (urllib.error.URLError, OSError)) or "network error" in text:
                return ProviderErrorKind.NETWORK
        return ProviderErrorKind.UNKNOWN

    def _build_opener(self, proxy: str):
        clean_proxy = str(proxy or "").strip()
        if clean_proxy:
            return urllib.request.build_opener(
                urllib.request.ProxyHandler({"http": clean_proxy, "https": clean_proxy})
            )
        return urllib.request.build_opener(urllib.request.ProxyHandler({}))

    def _sync_http(
        self,
        method: str,
        path: str,
        *,
        api_key: str,
        proxy: str = "",
        query: dict | None = None,
        body: dict | None = None,
        raw_body: bytes | None = None,
        content_type: str = "application/json",
        extra_headers: dict | None = None,
        timeout: int = 30,
        options: dict | None = None,
    ) -> bytes:
        base_url = self._resolve_base_url(options)
        url = f"{base_url}{path}"
        if query:
            url += "?" + urllib.parse.urlencode(
                {k: v for k, v in query.items() if v is not None}
            )
        headers = {
            "Authorization": f"Bearer {api_key}",
            "Accept": "application/json, application/octet-stream",
        }
        data_bytes = raw_body
        if body is not None:
            data_bytes = json.dumps(body, ensure_ascii=False).encode("utf-8")
            headers["Content-Type"] = "application/json"
        elif raw_body is not None:
            headers["Content-Type"] = content_type
        if extra_headers:
            headers.update(extra_headers)

        req = urllib.request.Request(url, data=data_bytes, headers=headers, method=method)
        opener = self._build_opener(proxy)
        try:
            with opener.open(req, timeout=timeout) as resp:
                return resp.read()
        except urllib.error.HTTPError as exc:
            err_body = ""
            try:
                err_body = exc.read().decode("utf-8", errors="replace")
            except Exception:
                pass
            raise FreestyleAPIError(
                exc.code,
                f"{exc.code}: Freestyle API error on {method} {path}: {err_body[:240] or exc.reason}",
                err_body,
            ) from None
        except urllib.error.URLError as exc:
            reason = getattr(exc, "reason", None)
            if isinstance(reason, TimeoutError) or "timed out" in str(reason or "").lower():
                raise TimeoutError(f"Freestyle request timed out: {reason}") from exc
            raise FreestyleAPIError(None, f"Freestyle network error: {exc.reason}") from exc

    async def _request_bytes(self, method: str, path: str, **kwargs) -> bytes:
        return await asyncio.to_thread(self._sync_http, method, path, **kwargs)

    async def _request_json(self, method: str, path: str, **kwargs):
        raw = await self._request_bytes(method, path, **kwargs)
        return _parse_json_bytes(raw)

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
    ) -> FreestyleSandboxHandle:
        granted = timeout
        if on_start is not None:
            maybe_granted = on_start()
            if maybe_granted is not None:
                granted = int(maybe_granted)

        opts = options or {}
        payload = {
            "metadata": metadata or {},
            "ttlSeconds": int(granted),
            "autoDeleteSeconds": int(opts.get("auto_delete_seconds", 86400)),
            "firewall": opts.get("firewall", _DEFAULT_FIREWALL),
        }
        if template:
            payload["snapshotId"] = template
        if opts.get("vcpus") is not None:
            payload["vcpus"] = int(opts["vcpus"])
        if opts.get("memory_mib") is not None:
            payload["memoryMiB"] = int(opts["memory_mib"])

        data = await self._request_json(
            "POST",
            "/v5/vms",
            api_key=api_key,
            proxy=proxy,
            body=payload,
            timeout=30,
            options=options,
        )
        vm_id = str(data.get("id") or data.get("vmId") or "")
        if not vm_id:
            raise FreestyleAPIError(None, "Freestyle create response did not return VM id.")
        handle = FreestyleSandboxHandle(
            self, vm_id, api_key=api_key, proxy=proxy, options=options,
        )
        # 确保默认工作目录存在，避免后续首次工作目录切换失败
        try:
            await handle.run_command(f"mkdir -p {shlex_quote(self.upload_dir)}", timeout=20)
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
    ) -> FreestyleSandboxHandle:
        vm_id = urllib.parse.quote(str(sandbox_id), safe="")
        await self._request_json(
            "POST",
            f"/v5/vms/{vm_id}/start",
            api_key=api_key,
            proxy=proxy,
            body={},
            timeout=30,
            options=options,
        )
        return FreestyleSandboxHandle(
            self, str(sandbox_id), api_key=api_key, proxy=proxy, options=options,
        )

    async def pause_by_id(
        self,
        *,
        api_key: str,
        sandbox_id: str,
        proxy: str = "",
        options: dict | None = None,
    ):
        vm_id = urllib.parse.quote(str(sandbox_id), safe="")
        return await self._request_json(
            "POST",
            f"/v5/vms/{vm_id}/pause",
            api_key=api_key,
            proxy=proxy,
            body={},
            timeout=30,
            options=options,
        )

    async def kill_by_id(
        self,
        *,
        api_key: str,
        sandbox_id: str,
        proxy: str = "",
        options: dict | None = None,
    ):
        vm_id = urllib.parse.quote(str(sandbox_id), safe="")
        return await self._request_bytes(
            "DELETE",
            f"/v5/vms/{vm_id}",
            api_key=api_key,
            proxy=proxy,
            timeout=30,
            options=options,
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
        vm_id = urllib.parse.quote(str(sandbox_id), safe="")
        try:
            data = await self._request_json(
                "GET",
                f"/v5/vms/{vm_id}",
                api_key=api_key,
                proxy=proxy,
                timeout=timeout,
                options=options,
            )
        except Exception as exc:
            if self.is_not_found(exc):
                return None
            raise
        raw_state = str(data.get("state") or "").lower()
        state = "running" if raw_state == "running" else (
            "paused" if raw_state in ("paused", "stopped", "hibernated") else "unknown"
        )
        return CloudSandboxInfo(
            sandbox_id=str(data.get("id") or sandbox_id),
            state=state,
            metadata=dict(data.get("metadata") or {}),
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
        data = await self._request_json(
            "GET",
            "/v5/vms",
            api_key=api_key,
            proxy=proxy,
            query={"limit": 1000},
            timeout=20,
            options=options,
        )
        vms = data.get("vms") if isinstance(data, dict) else data
        if not isinstance(vms, list):
            return [], True
        results = []
        for item in vms:
            if not isinstance(item, dict):
                continue
            raw_state = str(item.get("state") or "").lower()
            if raw_state in ("deleted", "destroyed", "terminated"):
                continue
            item_meta = dict(item.get("metadata") or {})
            if metadata and not all(item_meta.get(k) == v for k, v in metadata.items()):
                continue
            state = "running" if raw_state == "running" else (
                "paused" if raw_state in ("paused", "stopped", "hibernated") else "unknown"
            )
            results.append(
                CloudSandboxInfo(
                    sandbox_id=str(item.get("id") or ""),
                    state=state,
                    metadata=item_meta,
                    provider_id=self.provider_id,
                )
            )
        return results, True

    async def test_connection(
        self, *, api_key: str, proxy: str = "", options: dict | None = None,
    ) -> dict:
        started = time.monotonic()
        await self._request_json(
            "GET",
            "/v5/vms",
            api_key=api_key,
            proxy=proxy,
            query={"limit": 1},
            timeout=15,
            options=options,
        )
        latency_ms = round((time.monotonic() - started) * 1000.0, 1)
        return {"ok": True, "provider_id": self.provider_id, "latency_ms": latency_ms}
