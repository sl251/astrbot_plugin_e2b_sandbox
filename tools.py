"""注册给大语言模型（LLM）调用的 多云沙箱 FunctionTool 工具定义与异常脱敏包装器。"""

import traceback
from dataclasses import dataclass, field
from functools import wraps
from typing import Any

from astrbot.api import FunctionTool, logger
from astrbot.api.event import AstrMessageEvent

from .execution_policy import CLOUD_EXECUTION_TOOL
from .runtime_capacity import SandboxBusyError
from .usage_store import UsageLimitReached


def sandbox_action(method):
    """捕获并发繁忙与未预期异常，并在日志与返回文本中统一脱敏 API Key。"""
    @wraps(method)
    async def wrapped(self, *args, **kwargs):
        try:
            return await method(self, *args, **kwargs)
        except SandboxBusyError as exc:
            return f"Busy: {exc} Do not retry immediately in this turn."
        except UsageLimitReached as exc:
            return str(exc)
        except Exception as exc:
            logger.error(f"[Cloud Sandbox] {method.__name__} failed: {self._key_pool.redact(traceback.format_exc())}")
            return f"Error: {self._key_pool.redact(exc)}"
    return wrapped


@dataclass
class RunPythonCodeTool(FunctionTool):
    plugin: Any = field(repr=False, default=None)
    name: str = CLOUD_EXECUTION_TOOL
    description: str = (
        "Execute Python in the plugin's isolated session cloud sandbox. "
        "The plugin routes new sessions to a configured provider and reuses existing sandboxes. "
        "Use SANDBOX_UPLOAD_DIR as the Python string path to the attachment directory. "
        "Access follows plugin policy independently of AstrBot admin status. "
        "This is not the AstrBot host or AstrBot's built-in sandbox."
    )
    parameters: dict = field(
        default_factory=lambda: {
            "type": "object",
            "properties": {
                "code": {
                    "type": "string",
                    "description": "Python code to execute inside the sandbox.",
                },
                "template": {
                    "type": "string",
                    "description": "Optional provider-specific template for a new sandbox. Omit for automatic selection.",
                },
                "auto_pause": {
                    "type": "boolean",
                    "description": "Request auto-pause after execution if supported. Defaults to true.",
                },
            },
            "required": ["code"],
        }
    )

    async def run(
        self,
        event: AstrMessageEvent,
        code: str,
        template: str = "",
        auto_pause: bool = True,
    ):
        return await self.plugin.run_python_code(
            event,
            code=code,
            template=template,
            auto_pause=auto_pause,
        )


@dataclass
class CreateSandboxTool(FunctionTool):
    plugin: Any = field(repr=False, default=None)
    name: str = "cloud_sandbox_create"
    description: str = (
        "Explicitly pre-warm a sandbox for the current session without running code. "
        "Python execution creates or reuses a sandbox automatically."
    )
    parameters: dict = field(
        default_factory=lambda: {
            "type": "object",
            "properties": {
                "template": {
                    "type": "string",
                    "description": "Optional provider-specific template. Omit to use the configured default.",
                },
            },
        }
    )

    async def run(self, event: AstrMessageEvent, template: str = ""):
        return await self.plugin.create_session_sandbox(event, template=template)


@dataclass
class ResumeSandboxTool(FunctionTool):
    plugin: Any = field(repr=False, default=None)
    name: str = "cloud_sandbox_resume"
    description: str = "Resume or reconnect to the current session's existing sandbox."
    parameters: dict = field(
        default_factory=lambda: {
            "type": "object",
            "properties": {
                "_": {
                    "type": "string",
                    "description": "Optional placeholder parameter for provider compatibility. Ignore this field.",
                },
            },
        }
    )

    async def run(self, event: AstrMessageEvent, _: str = ""):
        return await self.plugin.resume_session_sandbox(event)


@dataclass
class PauseSandboxTool(FunctionTool):
    plugin: Any = field(repr=False, default=None)
    name: str = "cloud_sandbox_pause"
    description: str = "Request a pause if supported. Memory retention depends on the provider and pause mode."
    parameters: dict = field(
        default_factory=lambda: {
            "type": "object",
            "properties": {
                "_": {
                    "type": "string",
                    "description": "Optional placeholder parameter for provider compatibility. Ignore this field.",
                },
            },
        }
    )

    async def run(self, event: AstrMessageEvent, _: str = ""):
        return await self.plugin.pause_session_sandbox(event)


@dataclass
class KillSandboxTool(FunctionTool):
    plugin: Any = field(repr=False, default=None)
    name: str = "cloud_sandbox_kill"
    description: str = "Kill the current session's sandbox and delete its state permanently."
    parameters: dict = field(
        default_factory=lambda: {
            "type": "object",
            "properties": {
                "_": {
                    "type": "string",
                    "description": "Optional placeholder parameter for provider compatibility. Ignore this field.",
                },
            },
        }
    )

    async def run(self, event: AstrMessageEvent, _: str = ""):
        return await self.plugin.kill_session_sandbox(event)


@dataclass
class SandboxStatusTool(FunctionTool):
    plugin: Any = field(repr=False, default=None)
    name: str = "cloud_sandbox_status"
    description: str = "Get the session sandbox ID, provider, status, directories, pause mode, template and last activity."
    parameters: dict = field(
        default_factory=lambda: {
            "type": "object",
            "properties": {
                "_": {
                    "type": "string",
                    "description": "Optional placeholder parameter for provider compatibility. Ignore this field.",
                },
            },
        }
    )

    async def run(self, event: AstrMessageEvent, _: str = ""):
        return await self.plugin.get_session_sandbox_status(event)


@dataclass
class ListFilesTool(FunctionTool):
    plugin: Any = field(repr=False, default=None)
    name: str = "cloud_sandbox_list_files"
    description: str = "List unexpired generated files cached for the current session, including earlier executions."
    parameters: dict = field(
        default_factory=lambda: {
            "type": "object",
            "properties": {
                "_": {
                    "type": "string",
                    "description": "Optional placeholder parameter for provider compatibility. Ignore this field.",
                },
            },
        }
    )

    async def run(self, event: AstrMessageEvent, _: str = ""):
        return await self.plugin.e2b_list_files(event)


@dataclass
class SendFileTool(FunctionTool):
    plugin: Any = field(repr=False, default=None)
    name: str = "cloud_sandbox_send_file"
    description: str = "Send one cached generated file to the user by export name, source path, or 1-based index."
    parameters: dict = field(
        default_factory=lambda: {
            "type": "object",
            "properties": {
                "file_name": {
                    "type": "string",
                    "description": "Exact cached export name or source path.",
                },
                "file_index": {
                    "type": "integer",
                    "description": "1-based index of the cached export when its name is unknown.",
                },
            },
        }
    )

    async def run(self, event: AstrMessageEvent, file_name: str = "", file_index: int = 0):
        return await self.plugin.e2b_send_file(event, file_name=file_name, file_index=file_index)
