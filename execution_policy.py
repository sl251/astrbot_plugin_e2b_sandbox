"""单次请求级执行路由策略与工具可见性裁剪；底层工具自身的权限校验始终保留。"""

from copy import copy

from .constants import PLUGIN_NAME
from .utils import config_get


LOCAL_EXECUTION_TOOLS = (
    "astrbot_execute_shell",
    "astrbot_execute_python",
    "astrbot_shell_session",
)
CLOUD_EXECUTION_TOOL = "cloud_sandbox_run_python_code"
PLUGIN_SOURCES = {PLUGIN_NAME, f"sl251/{PLUGIN_NAME}"}
CLOUD_OPERATIONS = ("run_python_code", "create", "resume", "pause", "kill", "status", "list_files", "send_file")
LEGACY_TOOL_NAMES = {f"e2b_sandbox_{op}": f"cloud_sandbox_{op}" for op in CLOUD_OPERATIONS}

LOCAL_RESTRICTED_PROMPT = """
[Execution permissions for this request]
The current user cannot execute host-local Shell, Python, or shell sessions.
The cloud sandbox plugin has its own access policy. Use only tools available
in this request. Do not invent a tool or a sub-agent handoff.
"""

CLOUD_DEFAULT_PROMPT = f"""
[Default code execution environment: multi-provider cloud sandbox]
For calculations, plotting, code execution and processing attachments, prefer
{CLOUD_EXECUTION_TOOL}. The plugin chooses the provider for a new session
and reuses its sandbox. Shell commands can run there via Python subprocess.
The plugin, AstrBot's built-in sandbox and the host have separate files and
processes. Use the requested environment for explicit host or server tasks.
Never switch to host execution to bypass a cloud failure.
"""


def has_legacy_persona(context):
    """兼容数据库中直接列出的旧工具名和按插件分组的选择。"""
    manager = getattr(context, "persona_manager", None)
    personas = getattr(manager, "personas", None) or getattr(manager, "personas_v3", None) or ()
    for persona in personas:
        entries = persona.get("tools") if isinstance(persona, dict) else getattr(persona, "tools", None)
        for entry in entries or ():
            if isinstance(entry, str) and entry in LEGACY_TOOL_NAMES:
                return True
            if (
                isinstance(entry, dict)
                and entry.get("kind") == "tool"
                and entry.get("source") == "plugin"
                and entry.get("source_id") in PLUGIN_SOURCES
                and any(isinstance(item, str) and item in LEGACY_TOOL_NAMES for item in entry.get("items") or ())
            ):
                return True
    return False


def expose_cloud_tools(request, plugin):
    """只改当前请求中已通过宿主筛选的工具副本，权限包装和回调保持不变。"""
    tool_set = getattr(request, "func_tool", None)
    tools = getattr(tool_set, "tools", None) or ()
    published = {tool.name for tool in tools}
    replacements = {}
    for tool in tools:
        new_name = LEGACY_TOOL_NAMES.get(tool.name)
        if not new_name or new_name in published or not getattr(tool, "active", True):
            continue
        ref = getattr(tool, "resource_ref", None)
        # 4.29 的权限代理没有 resource_ref，包装的原工具仍持有插件实例。
        owner = getattr(getattr(tool, "_wrapped", tool), "plugin", None)
        if owner is not plugin and getattr(ref, "source_id", None) not in PLUGIN_SOURCES:
            continue
        renamed = copy(tool)
        renamed.name = new_name
        # AstrBot 的权限代理在 call() 中按 self.name 读取旧权限，保留原实例上的绑定。
        if callable(getattr(tool, "call", None)):
            renamed.call = tool.call
        replacements[id(tool)] = renamed
    if replacements:
        filtered = copy(tool_set)
        filtered.tools = [replacements.get(id(tool), tool) for tool in tools]
        request.func_tool = filtered


def cloud_instructions(tool_set):
    hints = [
        "[Cloud sandbox] This plugin is session-scoped. Reuse the session for follow-up work. "
        "Running Python creates or reconnects automatically. Do not use a top-level return. "
        "The plugin requests auto-pause by default. Memory retention depends on the provider. "
        "Never send sandbox paths as host attachments."
    ]
    lifecycle = [
        f"cloud_sandbox_{op}" for op in ("status", "create", "pause", "resume", "kill")
        if _has_active_tool(tool_set, f"cloud_sandbox_{op}")
    ]
    if lifecycle:
        hints.append("Use lifecycle tools only when needed: " + ", ".join(lifecycle) + ".")
    if _has_active_tool(tool_set, "cloud_sandbox_list_files"):
        hints.append("Find cached exports with cloud_sandbox_list_files.")
    if _has_active_tool(tool_set, "cloud_sandbox_send_file"):
        hints.append("Deliver the chosen export with cloud_sandbox_send_file.")
    return " ".join(hints)


def _has_active_tool(tool_set, name):
    getter = getattr(tool_set, "get_tool", None)
    tool = getter(name) if callable(getter) else None
    return tool is not None and bool(getattr(tool, "active", True))


def _local_execution_restricted(context, event, logger):
    # 缺少会话来源标识时绝不回退使用全局默认配置
    origin = getattr(event, "unified_msg_origin", None)
    if not origin or not callable(getattr(context, "get_config", None)):
        return False
    try:
        settings = context.get_config(umo=origin).get("provider_settings", {})
        return (
            settings.get("computer_use_runtime") == "local"
            and bool(settings.get("computer_use_require_admin", True))
            and not event.is_admin()
        )
    except Exception as exc:
        # 旧版或第三方宿主仍保留其原生工具执行权限检查
        logger.warning(f"[E2B] Cannot determine host execution policy: {type(exc).__name__}")
        return False


def apply_execution_policy(context, event, request, config, logger):
    """仅对当前请求副本应用本机工具隐藏与云端默认路由引导，返回直接执行工具是否可用。"""
    tool_set = getattr(request, "func_tool", None)
    if _local_execution_restricted(context, event, logger):
        if config_get(config, "hide_restricted_local_tools", True) is not False:
            if any(_has_active_tool(tool_set, name) for name in LOCAL_EXECUTION_TOOLS):
                try:
                    # 仅浅拷贝工具集合容器与列表，绝不深拷贝插件实例或内部异步锁
                    filtered = copy(tool_set)
                    filtered.tools = list(tool_set.tools)
                    for name in LOCAL_EXECUTION_TOOLS:
                        filtered.remove_tool(name)
                    request.func_tool = tool_set = filtered
                except (AttributeError, TypeError) as exc:
                    logger.warning(f"[E2B] Cannot filter this host's tool set: {type(exc).__name__}")
        if LOCAL_RESTRICTED_PROMPT not in request.system_prompt:
            request.system_prompt += "\n" + LOCAL_RESTRICTED_PROMPT

    available = _has_active_tool(tool_set, CLOUD_EXECUTION_TOOL)
    if available and config_get(config, "prefer_e2b_for_code", True) is not False:
        if CLOUD_DEFAULT_PROMPT not in request.system_prompt:
            request.system_prompt += "\n" + CLOUD_DEFAULT_PROMPT
    return available
