"""Freestyle MicroVM 云沙箱纯 REST Provider 适配器（零第三方重依赖）。"""

import asyncio
import hashlib
import json
import time
import types
import urllib.error
import urllib.parse
import urllib.request

from ..file_transfer import HTTPOnlyRedirectHandler, SafeHTTPHandler, SafeHTTPSHandler, validate_http_url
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
        timeout_ms = max(1000, min(300000, int(timeout) * 1000))
        linux_user = str((self._options or {}).get("linux_user") or "root").strip() or "root"
        payload = {
            "command": command,
            "timeoutMs": timeout_ms,
            "linuxUser": linux_user,
        }
        data = await self._provider._request_json(
            "POST",
            f"/v5/vms/{urllib.parse.quote(self.sandbox_id, safe='')}/exec-await",
            api_key=self._api_key,
            proxy=self._proxy,
            body=payload,
            timeout=max(30, min(330, int(timeout) + 30)),
            options=self._options,
        )
        stdout = data.get("stdout") or ""
        stderr = data.get("stderr") or ""
        status_code = data.get("statusCode")
        return types.SimpleNamespace(
            stdout=stdout,
            stderr=stderr,
            exit_code=-1 if status_code is None else int(status_code),
            timed_out=status_code is None,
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
                query={"path": remote_path, "sha256": digest, "mode": 420},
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
            body={"path": remote_path, "size": len(content), "sha256": digest, "mode": 420},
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
                    query={"offset": offset},
                    raw_body=chunk,
                    content_type="application/octet-stream",
                    timeout=60,
                    options=self._options,
                )
                next_offset = int(res.get("receivedBytes") or (offset + len(chunk)))
                offset = max(next_offset, offset + len(chunk))
            await self._provider._request_bytes(
                "POST",
                f"{upload_path}/commit",
                api_key=self._api_key,
                proxy=self._proxy,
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

    async def set_timeout(self, seconds: int) -> bool:
        vm_id = urllib.parse.quote(self.sandbox_id, safe="")
        await self._provider._request_json(
            "PATCH",
            f"/v5/vms/{vm_id}",
            api_key=self._api_key,
            proxy=self._proxy,
            body={"maxRunSeconds": max(1, int(seconds))},
            timeout=20,
            options=self._options,
        )
        return True


class FreestyleProvider(SandboxProvider):
    """基于官方 REST API (`/v5/vms`) 的 Freestyle MicroVM 适配器。"""

    provider_id = "freestyle"
    display_name = "Freestyle"
    api_version = "1"
    work_dir = DEFAULT_FREESTYLE_WORK_DIR
    upload_dir = DEFAULT_FREESTYLE_UPLOAD_DIR
    min_create_interval_seconds = 0.0
    free_tier_summary = "月含 200 vCPU-h / 400 GiB-h / 50 GB（Free 上限 10 并发 · 10 保存 VM）"
    default_lane = "monthly_free"
    config_schema = (
        {"name": "template", "label": "默认快照", "type": "string", "placeholder": "如 freestyle/ubuntu-sm（留空为 ubuntu）"},
        {"name": "base_url", "label": "自定义 API 地址", "type": "string", "placeholder": "默认 https://api.freestyle.sh"},
        {"name": "allow_private_endpoint", "label": "允许私网端点", "type": "bool", "default": False},
    )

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
            extend_timeout=True,
            inventory_list=True,
            metadata_filter=True,
            quota_query=True,
            custom_template=True,
        )

    def normalize_metadata(self, metadata: dict | None) -> dict[str, str]:
        return self._sanitize_metadata(metadata)

    def _resolve_base_url(self, options: dict | None = None) -> str:
        raw = str((options or {}).get("base_url") or self._default_base_url).strip().rstrip("/")
        allow_private = self._allow_private_endpoint or bool((options or {}).get("allow_private_endpoint"))
        if raw != DEFAULT_FREESTYLE_BASE_URL and not allow_private:
            validate_http_url(raw)
        return raw

    def api_error_status(self, exc: BaseException) -> int | None:
        return getattr(exc, "status_code", None)

    @staticmethod
    def _extract_error_code(exc: BaseException) -> str:
        raw_body = getattr(exc, "body", "")
        if not raw_body:
            return ""
        try:
            parsed = json.loads(raw_body)
            if isinstance(parsed, dict) and parsed.get("code"):
                return str(parsed["code"]).strip().upper()
        except Exception:
            pass
        return ""

    @staticmethod
    def _sanitize_metadata(metadata: dict | None) -> dict[str, str]:
        """按 Freestyle OpenAPI 限制裁剪元数据：最多 64 项，键值均不超过 63 字符。"""
        if not metadata:
            return {}
        clean: dict[str, str] = {}
        for k, v in metadata.items():
            key = str(k or "").strip()[:63]
            if not key:
                continue
            clean[key] = str("" if v is None else v)[:63]
            if len(clean) >= 64:
                break
        return clean

    @staticmethod
    def _map_vm_state(raw_state: str) -> str:
        state = str(raw_state or "").strip().lower()
        if state in ("starting", "running"):
            return "running"
        if state in ("pausing", "paused", "stopped", "hibernated"):
            return "paused"
        return "unknown"

    def classify_error(self, exc: BaseException) -> ProviderErrorKind:
        if isinstance(exc, (asyncio.TimeoutError, TimeoutError)):
            return ProviderErrorKind.TIMEOUT
        status = self.api_error_status(exc)
        body_code = self._extract_error_code(exc)
        text = (str(exc) + " " + str(getattr(exc, "body", ""))).lower()
        if status is None and any(k in text for k in ("timed out", "timeout")):
            return ProviderErrorKind.TIMEOUT
        if status in (401, 403) or body_code in ("UNAUTHORIZED", "UNAUTHORIZED_ERROR", "FORBIDDEN"):
            return ProviderErrorKind.AUTH
        if status == 402 or (
            status in (400, 429)
            and any(k in text for k in ("allowance", "credit", "billing", "insufficient", "quota"))
        ) or (
            body_code == "LIMIT_EXCEEDED"
            and any(k in text for k in ("saved", "snapshot", "disk", "quota", "allowance", "plan"))
        ):
            return ProviderErrorKind.QUOTA_EXHAUSTED
        if status == 429 or body_code in ("RATE_LIMITED", "TOO_MANY_REQUESTS", "LIMIT_EXCEEDED"):
            return ProviderErrorKind.RATE_LIMITED
        if status == 404 or body_code in ("NOT_FOUND", "ROUTE_NOT_FOUND"):
            return ProviderErrorKind.NOT_FOUND
        if body_code in ("VM_NON_RESPONSIVE", "INTERNAL_ERROR"):
            return ProviderErrorKind.NETWORK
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
        allow_priv = self._allow_private_endpoint or (
            isinstance(options, dict) and options.get("allow_private_endpoint") is True
        )
        opener = self._build_opener(proxy, url, allow_private=allow_priv)
        deadline = time.monotonic() + max(5.0, float(timeout))
        try:
            with opener.open(req, timeout=timeout) as resp:
                buf = bytearray()
                while True:
                    if time.monotonic() >= deadline:
                        raise TimeoutError(f"Freestyle response timed out after {timeout}s")
                    chunk = resp.read(262144)
                    if not chunk:
                        break
                    buf.extend(chunk)
                    if time.monotonic() >= deadline:
                        raise TimeoutError(f"Freestyle response timed out after {timeout}s")
                return bytes(buf)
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

    async def _wait_for_running(
        self,
        *,
        api_key: str,
        sandbox_id: str,
        proxy: str = "",
        timeout: float = 15.0,
        options: dict | None = None,
    ) -> None:
        """当创建或唤醒返回 starting 过渡态时短暂轮询至 running，避免后续 exec-await 返回 409。"""
        deadline = time.monotonic() + max(1.0, float(timeout))
        while time.monotonic() < deadline:
            info = await self.get_info(
                api_key=api_key,
                sandbox_id=sandbox_id,
                proxy=proxy,
                timeout=15,
                options=options,
            )
            if info is None:
                raise FreestyleAPIError(404, f"VM {sandbox_id} vanished while waiting to start.")
            if info.state == "running":
                return
            await asyncio.sleep(0.2)
        raise TimeoutError(f"VM {sandbox_id} did not become running within {timeout}s.")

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
            "metadata": self._sanitize_metadata(metadata),
            "maxRunSeconds": max(1, int(granted)),
            "firewall": opts.get("firewall", _DEFAULT_FIREWALL),
        }
        if template:
            payload["snapshotId"] = template
        for opt_key, api_key_name in (
            ("auto_delete_seconds", "autoDeleteSeconds"),
            ("ttl_seconds", "ttlSeconds"),
            ("idle_timeout_seconds", "idleTimeoutSeconds"),
            ("max_run_total_seconds", "maxRunTotalSeconds"),
        ):
            if opts.get(opt_key) is not None:
                payload[api_key_name] = int(opts[opt_key])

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
        if str(data.get("state") or "").lower() == "starting":
            await self._wait_for_running(
                api_key=api_key,
                sandbox_id=vm_id,
                proxy=proxy,
                options=options,
            )
        handle = FreestyleSandboxHandle(
            self, vm_id, api_key=api_key, proxy=proxy, options=options,
        )
        # 优先使用官方原生 fs/mkdir 接口创建工作目录，若失败再降级 shell 命令
        encoded_vm = urllib.parse.quote(vm_id, safe="")
        try:
            await self._request_bytes(
                "POST",
                f"/v5/vms/{encoded_vm}/fs/mkdir",
                api_key=api_key,
                proxy=proxy,
                body={"path": self.upload_dir},
                timeout=20,
                options=options,
            )
        except Exception:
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
        try:
            data = await self._request_json(
                "POST",
                f"/v5/vms/{vm_id}/start",
                api_key=api_key,
                proxy=proxy,
                timeout=30,
                options=options,
            )
            if isinstance(data, dict) and str(data.get("state") or "").lower() == "starting":
                await self._wait_for_running(
                    api_key=api_key,
                    sandbox_id=str(sandbox_id),
                    proxy=proxy,
                    options=options,
                )
        except FreestyleAPIError as exc:
            if exc.status_code == 409:
                info = await self.get_info(
                    api_key=api_key,
                    sandbox_id=str(sandbox_id),
                    proxy=proxy,
                    timeout=15,
                    options=options,
                )
                if info is not None and info.state == "running":
                    return FreestyleSandboxHandle(
                        self, str(sandbox_id), api_key=api_key, proxy=proxy, options=options,
                    )
            raise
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
        try:
            return await self._request_json(
                "POST",
                f"/v5/vms/{vm_id}/pause",
                api_key=api_key,
                proxy=proxy,
                timeout=30,
                options=options,
            )
        except FreestyleAPIError as exc:
            if exc.status_code == 409:
                info = await self.get_info(
                    api_key=api_key,
                    sandbox_id=str(sandbox_id),
                    proxy=proxy,
                    timeout=15,
                    options=options,
                )
                if info is not None and info.state == "paused":
                    return {"id": info.sandbox_id, "state": "paused"}
            raise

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
        return CloudSandboxInfo(
            sandbox_id=str(data.get("id") or sandbox_id),
            state=self._map_vm_state(raw_state),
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
        page_limit = 200
        offset = 0
        fetched_raw = 0
        total_count = None
        results: list[CloudSandboxInfo] = []
        clean_filter = self._sanitize_metadata(metadata)
        meta_query = (
            ",".join(f"{k}:{v}" for k, v in clean_filter.items())
            if clean_filter
            else None
        )

        while True:
            query = {"limit": page_limit, "offset": offset}
            if meta_query:
                query["metadata"] = meta_query
            data = await self._request_json(
                "GET",
                "/v5/vms",
                api_key=api_key,
                proxy=proxy,
                query=query,
                timeout=20,
                options=options,
            )
            if isinstance(data, dict) and data.get("totalCount") is not None:
                total_count = int(data["totalCount"])
            vms = data.get("vms") if isinstance(data, dict) else data
            if not isinstance(vms, list) or not vms:
                break
            fetched_raw += len(vms)
            for item in vms:
                if not isinstance(item, dict):
                    continue
                raw_state = str(item.get("state") or "").lower()
                if raw_state in ("deleted", "destroyed", "terminated"):
                    continue
                item_meta = dict(item.get("metadata") or {})
                if clean_filter and not all(item_meta.get(k) == v for k, v in clean_filter.items()):
                    continue
                results.append(
                    CloudSandboxInfo(
                        sandbox_id=str(item.get("id") or ""),
                        state=self._map_vm_state(raw_state),
                        metadata=item_meta,
                        provider_id=self.provider_id,
                    )
                )
            if total_count is not None and fetched_raw >= total_count:
                break
            if len(vms) < page_limit:
                break
            offset += len(vms)

        complete = (total_count is None) or (fetched_raw >= total_count)
        return results, complete

    async def query_quota(
        self, *, api_key: str, proxy: str = "", options: dict | None = None,
    ) -> dict | None:
        """查询账户当前云端 VM 并发与保存槽位计数（不触发建机或计费）。"""
        data = await self._request_json(
            "GET",
            "/v5/vms",
            api_key=api_key,
            proxy=proxy,
            query={"limit": 1},
            timeout=15,
            options=options,
        )
        if not isinstance(data, dict):
            return None
        running = (
            int(data.get("runningCount") or 0)
            + int(data.get("startingCount") or 0)
            + int(data.get("pausingCount") or 0)
        )
        paused = int(data.get("pausedCount") or 0) + int(data.get("stoppedCount") or 0)
        saved = int(data.get("totalCount") if data.get("totalCount") is not None else (running + paused))
        return {
            "source": "fleet_counts",
            "running_count": running,
            "paused_count": paused,
            "saved_count": saved,
        }

    async def test_connection(
        self, *, api_key: str, proxy: str = "", options: dict | None = None,
    ) -> dict:
        started = time.monotonic()
        quota = await self.query_quota(api_key=api_key, proxy=proxy, options=options)
        latency_ms = round((time.monotonic() - started) * 1000.0, 1)
        result = {"ok": True, "provider_id": self.provider_id, "latency_ms": latency_ms}
        if isinstance(quota, dict):
            result.update({k: v for k, v in quota.items() if k != "source"})
        return result
